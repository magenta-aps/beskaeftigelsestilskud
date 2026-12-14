# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0
from datetime import date
from dateutil.parser import isoparse
from itertools import batched
from typing import Dict, List

from django.core.management import call_command
from django.db.models import OuterRef, Subquery

from suila.integrations.eskat.client import EskatClient
from suila.integrations.eskat.load import AnnualIncomeHandler
from suila.management.commands.common import SuilaBaseCommand
from suila.models import AnnualIncome, DataLoad, PersonYear


class Command(SuilaBaseCommand):
    def _handle(self):
        current_year = date.today().year
        from_date = f"01-01-{current_year - 5}"
        client = EskatClient.from_settings()
        locked_tax_calculations = client.get_locked_tax_calculation(from_date)
        person_years_to_recalculate = self.get_person_years_to_recalculate(
            locked_tax_calculations
        )
        # Group updated PersonYears by year
        year_sorted_dict: Dict[int, List[PersonYear | None]] = {
            person_year.year.year: [] for person_year in person_years
        }
        for person_year in person_years:
            year_sorted_dict[person_year.year.year].append(person_year)
        
        for year in year_sorted_dict.keys():
            updated_annual_incomes: List[AnnualIncome] = self.fetch_annual_income(
                year,
                year_sorted_dict[year],
            )

            for annual_income in updated_annual_incomes:
                # Genberegn tilskud for det pågældende skatteår
                # evt. ved kørsel af jobbet calculate_benefit:
                person_year = annual_income.person_year
                for month in range(1, 13):
                    call_command(
                        "calculate_benefit",
                        person_year.year.year,
                        month,
                        person_year.person.cpr,
                    )

            # Opret nye årsopgørelser
            # evt. ved kørsel af jobbet generate_final_settlements:
            ids = list(
                AnnualIncome.objects.filter(pk__in=updated_annual_incomes).values_list(
                    "person_year__person_id", flat=True
                )
            )
            for chunk in batched(ids, 50):
                call_command("generate_final_settlements", year, ids=chunk)

    def fetch_annual_income(self, year, person_years) -> List[AnnualIncome]:
        client = EskatClient.from_settings()
        changed: List[AnnualIncome] = []
        insert_chunk_size = 40

        for person_year in person_years:
            year_sorted_dict[person_year.year.year].append(person_year)

        load = DataLoad.objects.create(
            source="eskat",
            parameters={"year": year, "typ": "annualincome"},
        )
        annual_income_data: List[AnnualIncome] = []
        for person_year in person_years:
            annual_income_data.append(
                client.get_annual_income(
                    year,
                    person_year.person.cpr,
                )
            )

        for chunk in batched(annual_income_data, insert_chunk_size):
            changed += AnnualIncomeHandler.create_or_update_objects(
                chunk, load, self.stdout
            )
        return changed

    def fetch_annual_income_alternative(self, year) -> List[AnnualIncome]:
        latest_load = DataLoad.objects.order_by("-pk").first()
        call_command("load_eskat", year, "annualincome")
        new_load = DataLoad.objects.get(pk__gt=latest_load.pk)
        return list(AnnualIncome.objects.filter(load=new_load))

    def get_person_years_to_recalculate(ltcs):
        person_years_to_recalculate = []
        for ltc in ltcs:
            qs = PersonYear.objects.annotate(
                latest_annualincome_date=Subquery(
                    AnnualIncome.objects.filter(personyear=OuterRef("pk"))
                    .order_by("-created")
                    .values("created")[:1]
                ),
            ).filter(
                year=ltc["taxYear"],
                person__cpr=ltc["cprnumber"],
                latest_annualincome_date_lt=isoparse(ltc["lockDate"]),
            )
            if qs.exists:
                person_years_to_recalculate.append(qs.first())
        return person_years_to_recalculate
