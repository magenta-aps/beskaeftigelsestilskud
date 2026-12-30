# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0
from decimal import Decimal
from os import listdir

import pandas as pd
from django.core.management.base import BaseCommand
from django.db.models import F, IntegerField, Q
from django.db.models.functions import Cast
from django.utils import timezone
from django.utils.timezone import make_aware

from suila.models import (
    AnnualIncome,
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

            try:
                year_2025 = person.personyear_set.get(year=2025)
                year_2026 = person.personyear_set.get(year=2026)
            except PersonYear.DoesNotExist:
                # Person year must exist for people to be liable.
                print("Skipped: No person year")
                continue

            start_25 = make_aware(timezone.datetime(2025, 10, 1))
            end_25 = make_aware(timezone.datetime(2025, 12, 31))
            start_26 = make_aware(timezone.datetime(2026, 1, 1))
            end_26 = make_aware(timezone.datetime(2026, 12, 31))

            is_fully_tax_liable = year_2025.is_tax_liable_in_period(
                start_25, end_25
            ) and year_2026.is_tax_liable_in_period(start_26, end_26)

            if not is_fully_tax_liable:
                print("Skipped: Not fully liable")  # pragma: no cover
                continue  # pragma: no cover

            # Now only look at a period from 2025-10-01 to 2026-09-30 for income
            person_months = PersonMonth.objects.filter(
                Q(person_year__person=person),
                Q(person_year__year=2025, month__gte=10)
                | Q(person_year__year=2026, month__lte=9),
            )
            person_months = person_months.order_by("-id")
            """
            if not person_months.exists():
            """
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
                annual_b_income_2025 = annual_2025.summarized_b_income or Decimal("0")
            else:
                annual_b_income_2025 = Decimal("0")
            # Total amount of months w. B-tax in 2025 to adjust monthly B-income
            months_w_b_tax_2025 = PersonMonth.objects.filter(
                person_year__person=person,
                person_year__year=2025,
                has_paid_b_tax=True,
            ).count()

            months_w_b_tax_in_period = person_months.filter(
                person_year__year=2025, has_paid_b_tax=True
            ).count()

            if months_w_b_tax_2025:
                period_b_income_2025 = (
                    annual_b_income_2025
                    * months_w_b_tax_in_period
                    / months_w_b_tax_2025
                )
            else:
                # Spread over all three months.
                period_b_income_2025 = annual_b_income_2025 / 4  # pragma: no cover

            # We now have the person's B income for 2025 as we want to use it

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

            months_w_b_tax_2026 = person_months.filter(
                person_year__year=2026, has_paid_b_tax=True
            ).count()

            period_b_income_2026 = assessed_b_income_2026 * months_w_b_tax_2026 / 12

            # We now have B-income to be used for 2025 and 2026

            total_au_income_for_period = 0

            for person_month in person_months:
                for mir in person_month.monthlyincomereport_set.all():
                    mir_contribution = sum(
                        (
                            mir.salary_income,
                            mir.catchsale_income,
                            mir.public_assistance_income,
                            mir.alimony_income,
                            mir.dis_gis_income,
                            mir.retirement_pension_income,
                            mir.disability_pension_income,
                            mir.ignored_benefits_income,
                            mir.civil_servant_pension_income,
                            mir.other_pension_income,
                            mir.capital_income,
                            mir.u_income,
                        )
                    )
                    total_au_income_for_period += mir_contribution

            # We now have the A and UI income for the period

            # The person's total income is now equal to:
            # period_b_income_2025 + period_b_income_2026 + total_au_income_for_period

            # HOWEVER, we are still missing the education supplement income.

            edusup_total = 0
            months = [(2025, x) for x in range(10, 13)] + [
                (2026, x) for x in range(1, 10)
            ]

            for year, month in months:
                # Include Educational Support, if applicable
                edusup = edusup_df.loc[
                    (edusup_df["CPR"] == person.cpr)
                    & (edusup_df["TAX_YEAR"] == year)
                    & (edusup_df["MOUNTH"] == month),
                    "BELOEB",
                ]
                if not edusup.empty:
                    edusup_total += edusup.item()

            income_total = (
                period_b_income_2025
                + period_b_income_2026
                + total_au_income_for_period
                + edusup_total
            )
            if (
                not person_months.exists()
                and edusup == 0
                and period_b_income_2025 == Decimal("0")
                and assessed_b_income_2026 == Decimal("0")
            ):
                print(
                    f"Skipping {person} for not having income in calculation months"
                )  # pragma: no cover
                continue  # pragma: no cover

            # Drop people who earned more than 100.000kr.
            if income_total < Decimal("100_000"):  # pragma: no branch
                income_df_list.append({"CPR": person.cpr, "IncomeTotal": income_total})

        # Convert to DataFrame
        income_df = pd.DataFrame(income_df_list)
        income_df.to_csv("/upload/IncomeSum.csv", sep=";")
