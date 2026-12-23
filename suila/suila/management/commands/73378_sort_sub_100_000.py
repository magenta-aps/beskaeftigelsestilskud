# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0
from decimal import Decimal
from os import listdir

import pandas as pd
from django.core.management.base import BaseCommand
from django.db.models import (
    Case,
    DecimalField,
    F,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone

from suila.models import (
    AnnualIncome,
    MonthlyIncomeReport,
    Person,
    PersonMonth,
    PersonYear,
    PersonYearAssessment,
)


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument(
            "--edusup_files", type=str, default="/upload/Uddannelsesstøtte"
        )

    def handle(self, *args, **kwargs):
        edusup_files = kwargs["edusup_files"]
        today = timezone.now().date()
        minors = timezone.datetime(today.year - 18, today.month, today.day)

        # Get Adults into queryset
        adults = (
            Person.objects.annotate(
                bdate=Cast(F("cpr")[:2], output_field=IntegerField()),
                bmonth=Cast(F("cpr")[2:4], output_field=IntegerField()),
                byear=Cast(F("cpr")[4:6], output_field=IntegerField()),
                century_marker=Cast(F("cpr")[6], output_field=IntegerField()),
            )
            .exclude(  # Exclude those turning 18 in the next year
                Q(century_marker__in=[4, 9], byear__lt=37)
                | Q(century_marker__in=[5, 6, 7, 8], byear__lt=58),
                byear__gt=minors.year % 100,
            )
            .exclude(  # Exclude those turning 18 in current year
                Q(century_marker__in=[4, 9], byear__lt=37)
                | Q(century_marker__in=[5, 6, 7, 8], byear__lt=58),
                Q(bmonth__gt=minors.month)
                | Q(bmonth=minors.month, bdate__gt=minors.day),
                byear=minors.year % 100,
            )
            .prefetch_related("personyear_set__personmonth_set")
        )

        # Utilities for later use
        income_df_list = []
        edusup_df_list = []
        for f in listdir(edusup_files):
            edusup_df_list.append(
                pd.read_csv(
                    edusup_files + "/" + f,
                    sep=";",
                    index_col=False,
                    dtype={
                        "-": str,
                        "TAX_YEAR": int,
                        "MOUNTH": int,
                        "BELOEB": int,
                    },
                    converters={"CPR": lambda value: str(value).zfill(10)},
                )
            )
        edusup_df = pd.concat(edusup_df_list)

        # Get IDs for adults, who are fully tax liable in all of 2026 and Jan. 2027
        for person in adults:
            print(f"Handling {person}")
            skip = False
            person_months = PersonMonth.objects.filter(
                Q(person_year__person=person),
                Q(person_year__year=2025, month__gte=10)
                | Q(person_year__year=2026)
                | Q(person_year__year=2027, month=1),
            )
            if not person_months.exists():
                skip = True

            try:
                year_2025 = person.personyear_set.get(year=2025)
                year_2026 = person.personyear_set.get(year=2026)
            except PersonYear.DoesNotExist:
                # Person year must exist for people to be liable.
                skip = True

            start_25 = timezone.datetime(2025, 10, 1)
            end_25 = timezone.datetime(2025, 12, 31)
            start_26 = timezone.datetime(2026, 1, 1)
            end_26 = timezone.datetime(2026, 10, 31)

            is_fully_tax_liable = year_2025.is_tax_liable_in_period(
                start_25, end_25
            ) and year_2026.is_tax_liable_in_period(start_26, end_26)

            if not is_fully_tax_liable:
                skip = True

            if skip:
                print("Skipped")
                continue
            else:
                # Now only look at a period from 2025-10-01 to 2026-09-30 for income
                person_months = PersonMonth.objects.filter(
                    Q(person_year__person=person),
                    Q(person_year__year=2025, month__gte=10)
                    | Q(person_year__year=2026, month__lte=9),
                )
                person_months = person_months.order_by("-id")[:12]
                if not person_months.exists():
                    print(
                        f"Skipping {person} for not having income in calculation months"
                    )
                    continue

                # Use FinalSettlement B-Income data for 2025
                annual_2025 = (
                    AnnualIncome.objects.filter(
                        person_year__person=person,
                        person_year__year=2025,
                    )
                    .order_by("-created")
                    .first()
                )
                if annual_2025:
                    annual_2025.update_amounts()
                    annual_b_income_2025 = annual_2025.summarized_b_income or Decimal(
                        "0"
                    )
                else:
                    annual_b_income_2025 = Decimal("0")
                # Total amount of months w. B-tax in 2025 to adjust monthly B-income
                months_w_b_tax_2025 = PersonMonth.objects.filter(
                    person_year__person=person,
                    person_year__year=2025,
                    has_paid_b_tax=True,
                ).count()

                # Failsafe to handle person, who has 0 in both of these
                if months_w_b_tax_2025 < 1 and annual_b_income_2025 < 1:
                    months_w_b_tax_2025 = 1

                person_months = person_months.annotate(
                    months_w_b_tax_2025=Value(months_w_b_tax_2025),
                )

                # Use PersonYearAssessments for B-Tax information 2026
                assessed_2026 = PersonYearAssessment.objects.filter(
                    person_year__person=person,
                    person_year__year=2026,
                    latest=True,
                ).last()
                assessed_b_income_2026 = (
                    assessed_2026.assessed_b_incomes - assessed_2026.assessed_b_expenses
                    if assessed_2026
                    else Decimal("0")
                )

                person_months = person_months.annotate(
                    total_au_income=Coalesce(
                        Subquery(  # Calculate A+U income pr. month
                            MonthlyIncomeReport.objects.filter(
                                person_month=OuterRef("pk")
                            )
                            .order_by("-load__timestamp")
                            .annotate(
                                sum=Coalesce(
                                    Sum(
                                        F("salary_income")
                                        + F("catchsale_income")
                                        + F("public_assistance_income")
                                        + F("alimony_income")
                                        + F("dis_gis_income")
                                        + F("retirement_pension_income")
                                        + F("disability_pension_income")
                                        + F("ignored_benefits_income")
                                        + F("civil_servant_pension_income")
                                        + F("other_pension_income")
                                        + F("capital_income")
                                        + F("u_income")
                                    ),
                                    Decimal("0"),
                                )
                            )
                            .values("sum")[:1]
                        ),
                        Decimal("0"),
                    ),
                    assessed_b_income=Case(  # Estimate B-tax income pr. month
                        When(
                            has_paid_b_tax=True,
                            person_year__year=2025,
                            months_w_b_tax_2025__gt=0,
                            then=annual_b_income_2025 / F("months_w_b_tax_2025"),
                        ),
                        When(
                            has_paid_b_tax=True,
                            person_year__year=2026,
                            then=assessed_b_income_2026 / 12,
                        ),
                        default=Decimal("0"),
                        output_field=DecimalField(decimal_places=2),
                    ),
                )
                income_total = 0
                for month in person_months:
                    income_total += month.total_au_income + month.assessed_b_income
                    # Include Educational Support, if applicable
                    edusup = edusup_df.loc[
                        (edusup_df["CPR"] == person.cpr)
                        & (edusup_df["TAX_YEAR"] == month.person_year.year.year)
                        & (edusup_df["MOUNTH"] == month.month),
                        "BELOEB",
                    ]
                    if not edusup.empty:
                        income_total += edusup.item()

                # Drop people who earned more than 100.000kr.
                if income_total < Decimal("100_000"):  # pragma: no branch
                    income_df_list.append(
                        {"CPR": person.cpr, "IncomeTotal": income_total}
                    )

        # Convert to DataFrame
        income_df = pd.DataFrame(income_df_list)
        income_df.to_csv("/upload/IncomeSum.csv", sep=";")
