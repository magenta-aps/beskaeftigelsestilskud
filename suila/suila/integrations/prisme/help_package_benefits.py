# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal

from django.db.models import CharField, F, Q, QuerySet, Value
from django.db.models.functions import Cast, LPad, Substr

from suila.integrations.prisme.benefits import BaseExport
from suila.integrations.prisme.g68g69 import G68G69TransactionPair
from suila.models import HelpPackageBenefit, PrismeBatch, PrismeBatchItem


class HelpPackageBenefitExport(BaseExport):
    def __init__(self, year: int, posting_date: date, payment_date: date):
        if year >= date.today().year:
            raise ValueError(f"`year` must be less than {date.today().year}")
        self._year = year
        self._month = date.today().month
        self._posting_date = posting_date
        self._payment_date = payment_date

    def get_queryset(self):
        # Find the primary key of each latest `HelpPackageBenefit` for each `PersonYear`
        latest_per_person_year: QuerySet[HelpPackageBenefit] = (
            HelpPackageBenefit.objects.filter(payout_amount__gt=0)
            .order_by("person_year__pk", "-created")
            .distinct("person_year__pk")
        )
        pks: list[int] = list(latest_per_person_year.values_list("pk", flat=True))
        qs: QuerySet[HelpPackageBenefit] = HelpPackageBenefit.objects.filter(
            pk__in=pks,
            prismebatchitem__isnull=True,
            payout_amount__isnull=False,
        )
        # Annotate with string version of CPR (zero-padded to 10 digits)
        qs = qs.annotate(
            identifier=LPad(
                Cast("person_year__person__cpr", CharField()),
                10,
                Value("0"),
            )
        )
        # Annotate with prefix (first two digits of CPR)
        qs = qs.annotate(prefix=Substr("identifier", 1, 2))
        # Order by prefix and CPR
        qs = qs.order_by("prefix", "person_year__person__cpr")
        return qs

    def get_prisme_account_alias_lookup(
        self, obj: HelpPackageBenefit
    ) -> tuple[str | None, int]:
        location_code: str | None = obj.person_year.person.location_code
        tax_year: int = self._year
        return location_code, tax_year

    def get_non_mod11_lookup(self, mod11_separate_cprs: list[str]) -> Q:
        return Q(person_year__person__cpr__in=mod11_separate_cprs)

    def get_posting_text(self, obj: HelpPackageBenefit) -> str:
        cpr: str = obj.identifier  # type: ignore[attr-defined]
        return f"SUILA-TAPIT-{cpr}-HJLP{self._year - 2000}"

    def get_transaction_text(self, obj: HelpPackageBenefit) -> str:
        return f"Suila.gl - Hjælpepakke {self._year}"

    def get_payment_amount(self, obj: HelpPackageBenefit) -> Decimal | None:
        result = obj.payout_amount
        return result.quantize(Decimal("1"), rounding=ROUND_HALF_EVEN)

    def get_payment_date(self, obj: HelpPackageBenefit) -> date:
        return self._payment_date

    def get_posting_date(self, obj: HelpPackageBenefit) -> date:
        return self._posting_date

    def get_destination_filename(self, prisme_batch: PrismeBatch) -> str:
        return (
            f"SUILA_hjaelpepakke_G68_export_{prisme_batch.prefix:02}_{self._year}.g68"
        )

    def get_control_list_data(self) -> QuerySet:
        # Fetch all Prisme batch items created for this year
        # that are related to a help package benefit
        prisme_batch_items: QuerySet[PrismeBatchItem] = (
            PrismeBatchItem.objects.select_related(
                "help_package_benefit__person_year__person"
            )
            .filter(
                help_package_benefit__person_year__year=self._year,
            )
            .order_by(
                "help_package_benefit__person_year__person__cpr",
                "prisme_batch__prefix",
            )
            .annotate(
                cpr=F("help_package_benefit__person_year__person__cpr"),
            )
        )
        return prisme_batch_items

    def get_control_list_filename(self) -> str:
        return f"SUILA_kontrolliste_hjaelpepakke_{self._year + 1}_{self._month:02}.csv"

    def print_start_banner(self, stdout, num_objects: int) -> None:
        stdout.write(
            f"Found {num_objects} object(s) to export for year={self._year} ..."
        )

    def print_success_banner(
        self, stdout, num_objects: int, num_succeeded_batches: int
    ) -> None:
        stdout.write(
            f"Exported {num_succeeded_batches} batch(es) ({num_objects} object(s)) "
            f"for year={self._year}."
        )

    def print_failed_banner(self, stdout, num_failed_batches: int):
        stdout.write(
            f"FAILED to export {num_failed_batches} batch(es) for year={self._year}."
        )

    def print_control_list_success_banner(self, stdout):
        stdout.write(f"Exported control list for year={self._year}.")

    def _get_prisme_batch_item_instance(
        self,
        prisme_batch: PrismeBatch,
        obj,
        transaction_pair: G68G69TransactionPair,
        invoice_no: str,
    ) -> PrismeBatchItem:
        return PrismeBatchItem(
            prisme_batch=prisme_batch,
            help_package_benefit=obj,
            g68_content=transaction_pair.g68,
            g69_content=transaction_pair.g69,
            invoice_no=invoice_no,
            paused=obj.person_year.person.paused,
        )
