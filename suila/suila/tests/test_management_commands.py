# SPDX-FileCopyrightText: 2025 Magenta ApS <info@magenta.dk>
#
# SPDX-License-Identifier: MPL-2.0

import logging
import random
from concurrent.futures import Future
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from typing import Any, Dict, Set
from unittest.mock import ANY, MagicMock, call, patch

import numpy as np
import pandas as pd
from common.tests.test_utils import BaseTestCase
from dateutil.relativedelta import relativedelta
from django.contrib.auth.models import Group
from django.core.management import CommandError, call_command
from django.db import connections
from django.forms import model_to_dict
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from requests.exceptions import HTTPError

from suila.models import (
    AnnualIncome,
    FinalSettlement,
    JobLog,
    ManagementCommands,
    MonthlyIncomeReport,
    Person,
    PersonMonth,
    PersonYear,
    PersonYearAssessment,
    StatusChoices,
    SuilaEboksMessage,
    TaxInformationPeriod,
    Year,
)


class CalculateStabilityScoreTest(BaseTestCase):

    def test_calculate_stability_score(self):

        for person_year in PersonYear.objects.all():
            self.assertEqual(person_year.stability_score_a, None)
            self.assertEqual(person_year.stability_score_b, None)

        self.call_command("calculate_stability_score", self.year, verbosity=3)
        for person_year in PersonYear.objects.filter(year__year=self.year.year + 1):
            self.assertGreater(person_year.stability_score_a, 0)
            self.assertGreater(person_year.stability_score_b, 0)

    @patch(
        "suila.management.commands.calculate_stability_score."
        "calculate_stability_score_for_entire_year"
    )
    def test_calculate_stability_score_nan_stability_scores(
        self, calculate_stability_score_for_entire_year
    ):
        df = pd.DataFrame(index=["1234567890", "1234567891"])

        df["A"] = [np.nan, np.nan]
        df["B"] = [np.nan, np.nan]

        calculate_stability_score_for_entire_year.return_value = df
        self.call_command("calculate_stability_score", self.year)

        for person_year in PersonYear.objects.all():
            self.assertEqual(person_year.stability_score_a, None)
            self.assertEqual(person_year.stability_score_b, None)

    @patch(
        "suila.management.commands.calculate_stability_score."
        "calculate_stability_score_for_entire_year"
    )
    def test_calculate_stability_score_missing_person(
        self, calculate_stability_score_for_entire_year
    ):
        df = pd.DataFrame(index=["1234567890"])

        df["A"] = [1]
        df["B"] = [1]

        calculate_stability_score_for_entire_year.return_value = df
        self.call_command("calculate_stability_score", self.year)

        for person_year in PersonYear.objects.filter(
            person__cpr="1234567890", year__year=self.year.year + 1
        ):
            self.assertEqual(person_year.stability_score_a, 1)
            self.assertEqual(person_year.stability_score_b, 1)

        for person_year in PersonYear.objects.filter(
            person__cpr="1234567891", year__year=self.year.year + 1
        ):
            self.assertEqual(person_year.stability_score_a, None)
            self.assertEqual(person_year.stability_score_b, None)


class CreateGroups(TestCase):
    def test_create_skattestyrelsen(self):
        call_command("create_groups")
        group = Group.objects.get(name="Skattestyrelsen")

        permissions = [p.codename for p in group.permissions.all()]

        self.assertIn("view_annualincome", permissions)
        self.assertIn("view_btaxpayment", permissions)
        self.assertIn("view_eboksmessage", permissions)
        self.assertIn("view_employer", permissions)
        self.assertIn("view_incomeestimate", permissions)
        self.assertIn("view_monthlyincomereport", permissions)
        self.assertIn("view_note", permissions)
        self.assertIn("view_noteattachment", permissions)
        self.assertIn("change_person", permissions)
        self.assertIn("view_data_analysis", permissions)
        self.assertIn("view_person", permissions)
        self.assertIn("view_personmonth", permissions)
        self.assertIn("view_personyear", permissions)
        self.assertIn("change_personyear", permissions)
        self.assertIn("view_personyearassessment", permissions)
        self.assertIn("view_personyearestimatesummary", permissions)
        self.assertIn("view_personyearu1aassessment", permissions)
        self.assertIn("can_download_reports", permissions)
        self.assertIn("use_adminsite_calculator_parameters", permissions)
        self.assertIn("view_year", permissions)

        self.assertEqual(len(permissions), 20)

    def test_create_borgerservice(self):
        call_command("create_groups")
        group = Group.objects.get(name="Borgerservice")

        permissions = [p.codename for p in group.permissions.all()]

        self.assertIn("view_annualincome", permissions)
        self.assertIn("view_btaxpayment", permissions)
        self.assertIn("view_eboksmessage", permissions)
        self.assertIn("view_employer", permissions)
        self.assertIn("view_incomeestimate", permissions)
        self.assertIn("view_monthlyincomereport", permissions)
        self.assertIn("view_note", permissions)
        self.assertIn("view_noteattachment", permissions)
        self.assertIn("view_person", permissions)
        self.assertIn("view_personmonth", permissions)
        self.assertIn("view_personyear", permissions)
        self.assertIn("view_personyearassessment", permissions)
        self.assertIn("view_personyearestimatesummary", permissions)
        self.assertIn("view_personyearu1aassessment", permissions)
        self.assertIn("view_year", permissions)

        self.assertEqual(len(permissions), 15)


class GetPersonInfoFromDAFO(TransactionTestCase):
    maxDiff = None

    def setUp(self):
        self.submit_patcher = patch(
            "suila.management.commands.get_person_info_from_dafo."
            "ThreadPoolExecutor.submit"
        )
        self.pitu_client_patcher = patch(
            "suila.management.commands.get_person_info_from_dafo.PituClient"
        )

        self.submit_mock = self.submit_patcher.start()
        self.pitu_client_mock = self.pitu_client_patcher.start()

        self.addCleanup(self.submit_mock.stop)
        self.addCleanup(self.pitu_client_mock.stop)

        # Mock ThreadPoolExecutor.submit to close connections when done
        # This allows for proper teardown of the test database
        def on_done(future):
            connections.close_all()

        def mock_submit(func, obj):
            future = Future()
            future.set_result(func(obj))
            future.add_done_callback(on_done)
            return future

        self.submit_mock.side_effect = mock_submit

        self.client_mock = self._get_mock_pitu_client()

        self.pitu_client_mock.from_settings.return_value = self.client_mock

    @patch(
        "suila.management.commands.get_person_info_from_dafo.Command._get_pitu_client"
    )
    def test_no_persons(self, mock_get_pitu_client: MagicMock):
        call_command(
            ManagementCommands.GET_PERSON_INFO_FROM_DAFO,
        )

        mock_get_pitu_client.assert_not_called()

    def test_http_404(self):
        # Test data
        self._create_person("0101709988")

        # Mocking
        response = MagicMock(status_code=404)
        self.client_mock.get_person_info.side_effect = HTTPError(response=response)
        self.pitu_client_mock.from_settings.return_value = self.client_mock

        stdout = StringIO()
        call_command(
            ManagementCommands.GET_PERSON_INFO_FROM_DAFO,
            verbosity=2,
            stdout=stdout,
            stderr=StringIO(),
        )
        self.assertIn("Could not find person", stdout.getvalue())

    @patch("suila.management.commands.get_person_info_from_dafo.Command.update_person")
    def test_error_processing_person(self, update_person_mock: MagicMock):
        # Test data
        self._create_person("0101709988")

        # Mocking
        update_person_mock.side_effect = ValueError("foo")

        stdout = StringIO()
        call_command(
            ManagementCommands.GET_PERSON_INFO_FROM_DAFO,
            verbosity=2,
            stdout=stdout,
            stderr=StringIO(),
        )
        self.assertIn("Error processing person: foo", stdout.getvalue())

    def test_unexpected_http_error(self):
        # Test data
        self._create_person("0101709988")

        # Mocking
        response = MagicMock(status_code=303)
        self.client_mock.get_person_info.side_effect = HTTPError(response=response)
        self.pitu_client_mock.from_settings.return_value = self.client_mock

        stdout = StringIO()
        call_command(
            ManagementCommands.GET_PERSON_INFO_FROM_DAFO,
            verbosity=2,
            stdout=stdout,
            stderr=StringIO(),
        )
        self.assertIn("Unexpected 303 error", stdout.getvalue())

    @patch(
        "suila.management.commands.get_person_info_from_dafo.Command._get_pitu_client"
    )
    def test_persons_with_no_personinfo(self, mock_get_pitu_client: MagicMock):
        # Test data
        person1 = self._create_person("0101709988")
        person2 = self._create_person("0102808877")
        person3 = self._create_person("0103907766")

        # Mocking
        mock_get_pitu_client.return_value = self._get_mock_pitu_client()

        # Invoke the command
        stdout = StringIO()
        stderr = StringIO()
        call_command(
            ManagementCommands.GET_PERSON_INFO_FROM_DAFO,
            verbosity=2,
            stdout=stdout,
            stderr=stderr,
        )

        self.assertEqual(
            mock_get_pitu_client.return_value.get_person_info.call_count, 3
        )
        mock_get_pitu_client.return_value.get_person_info.assert_has_calls(
            [
                call("0101709988"),
                call("0102808877"),
                call("0103907766"),
            ]
        )

        # Verify the persons got updated
        self.assertEqual(
            model_to_dict(Person.objects.get(pk=person1.id)),
            {
                "id": ANY,
                "load": None,
                "cpr": person1.cpr,
                "paused": ANY,
                "allow_pause": True,
                "pause_reason": None,
                "name": "Test One Magenta",
                "address_line_1": None,
                "address_line_2": None,
                "address_line_3": None,
                "address_line_4": None,
                "address_line_5": None,
                "full_address": "Silkeborgvej 260, 8230 Åbyhøj",
                "foreign_address": None,
                "country_code": "DK",
                "civil_state": None,
                "location_code": None,
                "welcome_letter": ANY,
                "welcome_letter_sent_at": ANY,
                "annual_income_estimate": None,
                "cpr_status": 1,
            },
        )

        self.assertEqual(
            model_to_dict(Person.objects.get(pk=person2.id)),
            {
                "id": ANY,
                "load": None,
                "cpr": person2.cpr,
                "paused": ANY,
                "allow_pause": True,
                "pause_reason": None,
                "name": "Test Two Magenta",
                "address_line_1": None,
                "address_line_2": None,
                "address_line_3": None,
                "address_line_4": None,
                "address_line_5": None,
                "full_address": "Silkeborgvej 261, 8230 Åbyhøj",
                "foreign_address": None,
                "country_code": "DK",
                "civil_state": None,
                "location_code": None,
                "welcome_letter": ANY,
                "welcome_letter_sent_at": ANY,
                "annual_income_estimate": None,
                "cpr_status": 1,
            },
        )

        self.assertEqual(
            model_to_dict(Person.objects.get(pk=person3.id)),
            {
                "id": ANY,
                "load": None,
                "cpr": person3.cpr,
                "paused": True,
                "allow_pause": True,
                "pause_reason": ANY,
                "name": "Test Three Magenta",
                "address_line_1": None,
                "address_line_2": None,
                "address_line_3": None,
                "address_line_4": None,
                "address_line_5": None,
                "full_address": "Silkeborgvej 262, 8230 Åbyhøj",
                "foreign_address": None,
                "country_code": "DK",
                "civil_state": None,
                "location_code": None,
                "welcome_letter": ANY,
                "welcome_letter_sent_at": ANY,
                "annual_income_estimate": None,
                "cpr_status": 70,
            },
        )

    @patch(
        "suila.management.commands.get_person_info_from_dafo.Command._get_pitu_client"
    )
    def test_persons_with_existing_personinfo(self, mock_get_pitu_client: MagicMock):
        # Test data
        self._create_person(
            "0101709988",
            name="Test One Magenta",
            full_address="Silkeborgvej 260, 8230 Åbyhøj",
            country_code="DK",
        )
        self._create_person(
            "0102808877",
            name="Test Two Magenta",
            full_address="Silkeborgvej 261, 8230 Åbyhøj",
            country_code="DK",
        )
        person3 = self._create_person("0103907766")
        person4 = self._create_person("0104906655")

        # Mocking
        mock_get_pitu_client.return_value = self._get_mock_pitu_client()

        # Invoke the command
        stdout = StringIO()
        stderr = StringIO()
        call_command(
            ManagementCommands.GET_PERSON_INFO_FROM_DAFO,
            verbosity=2,
            stdout=stdout,
            stderr=stderr,
        )

        # Should only fetch person-info for persons missing it, which in this test is 2
        self.assertEqual(
            mock_get_pitu_client.return_value.get_person_info.call_count, 2
        )
        mock_get_pitu_client.return_value.get_person_info.assert_has_calls(
            [
                call(person3.cpr),
                call(person4.cpr),
            ]
        )

    @patch(
        "suila.management.commands.get_person_info_from_dafo.Command._get_pitu_client"
    )
    def test_person_from_cpr(self, mock_get_pitu_client: MagicMock):
        # Mocking
        mock_get_pitu_client.return_value = self._get_mock_pitu_client()

        # Verify nothing happens if the person already have DAFO data
        person1 = self._create_person(
            "0101709988",
            name="Test One Magenta",
            full_address="Silkeborgvej 260, 8230 Åbyhøj",
            country_code="DK",
        )
        call_command(ManagementCommands.GET_PERSON_INFO_FROM_DAFO, cpr=person1.cpr)
        mock_get_pitu_client.return_value.assert_not_called()

        # Verify DAFO-data is fetched for a person without any DAFO-data
        person2 = self._create_person("0102808877")
        call_command(ManagementCommands.GET_PERSON_INFO_FROM_DAFO, cpr=person2.cpr)
        mock_get_pitu_client.return_value.get_person_info.assert_called_with(
            person2.cpr
        )
        self.assertEqual(
            model_to_dict(Person.objects.get(pk=person2.id)),
            {
                "id": ANY,
                "load": None,
                "cpr": person2.cpr,
                "paused": ANY,
                "allow_pause": True,
                "pause_reason": None,
                "name": "Test Two Magenta",
                "address_line_1": None,
                "address_line_2": None,
                "address_line_3": None,
                "address_line_4": None,
                "address_line_5": None,
                "full_address": "Silkeborgvej 261, 8230 Åbyhøj",
                "foreign_address": None,
                "country_code": "DK",
                "civil_state": None,
                "location_code": None,
                "welcome_letter": ANY,
                "welcome_letter_sent_at": ANY,
                "annual_income_estimate": None,
                "cpr_status": 1,
            },
        )

        # Verify DAFO-data is fetched for a person missing more than one of
        # the key DAFO-data-fields ("full_address" & "country_code" in this case)
        person3 = self._create_person("0103907766", name="Test 3")
        call_command(ManagementCommands.GET_PERSON_INFO_FROM_DAFO, cpr=person3.cpr)
        mock_get_pitu_client.return_value.get_person_info.assert_called_with(
            person3.cpr
        )
        self.assertEqual(
            model_to_dict(Person.objects.get(pk=person3.id)),
            {
                "id": ANY,
                "load": None,
                "cpr": person3.cpr,
                "paused": True,
                "allow_pause": True,
                "pause_reason": ANY,
                "name": "Test Three Magenta",
                "address_line_1": None,
                "address_line_2": None,
                "address_line_3": None,
                "address_line_4": None,
                "address_line_5": None,
                "full_address": "Silkeborgvej 262, 8230 Åbyhøj",
                "foreign_address": None,
                "country_code": "DK",
                "civil_state": None,
                "location_code": None,
                "welcome_letter": ANY,
                "welcome_letter_sent_at": ANY,
                "annual_income_estimate": None,
                "cpr_status": 70,
            },
        )

        # Verify DAFO-data is fetched for personens missing "just one" of
        # the key DAFO-data-fields.
        person4 = self._create_person(
            "0104906655", name="Test 4", full_address="Testvej 1337, 8000 Aarhus C"
        )
        call_command(ManagementCommands.GET_PERSON_INFO_FROM_DAFO, cpr=person4.cpr)
        mock_get_pitu_client.return_value.get_person_info.assert_called_with(
            person4.cpr
        )
        self.assertEqual(
            model_to_dict(Person.objects.get(pk=person4.id)),
            {
                "id": ANY,
                "load": None,
                "cpr": person4.cpr,
                "paused": True,
                "allow_pause": True,
                "pause_reason": ANY,
                "name": "Test Four Magenta",
                "address_line_1": None,
                "address_line_2": None,
                "address_line_3": None,
                "address_line_4": None,
                "address_line_5": None,
                "full_address": "Silkeborgvej 263, 8230 Åbyhøj",
                "foreign_address": None,
                "country_code": "DK",
                "civil_state": None,
                "location_code": None,
                "welcome_letter": ANY,
                "welcome_letter_sent_at": ANY,
                "annual_income_estimate": None,
                "cpr_status": 90,
            },
        )

    @patch(
        "suila.management.commands.get_person_info_from_dafo.Command._get_pitu_client"
    )
    def test_force_flag_no_cpr(self, mock_get_pitu_client: MagicMock):
        mock_get_pitu_client.return_value = self._get_mock_pitu_client()

        # Create test data
        person1 = self._create_person(
            "0101709988",
            name="Test 1",
            full_address="TestVej 1337, 1234 Oslo",
            country_code="NO",
        )
        person2 = self._create_person(
            "0102808877",
            name="Test 2",
            full_address="TestVej 2337, 1234 Oslo",
            country_code="NO",
        )

        # Invoke the CMD & assert
        call_command(
            ManagementCommands.GET_PERSON_INFO_FROM_DAFO,
            force=True,
        )

        self.assertEqual(
            mock_get_pitu_client.return_value.get_person_info.call_count, 2
        )
        mock_get_pitu_client.return_value.get_person_info.assert_has_calls(
            [
                call(person1.cpr),
                call(person2.cpr),
            ]
        )

        self.assertEqual(
            [model_to_dict(person) for person in Person.objects.all().order_by("pk")],
            [
                {
                    "id": ANY,
                    "load": None,
                    "cpr": person1.cpr,
                    "paused": ANY,
                    "allow_pause": True,
                    "pause_reason": None,
                    "name": "Test One Magenta",
                    "address_line_1": None,
                    "address_line_2": None,
                    "address_line_3": None,
                    "address_line_4": None,
                    "address_line_5": None,
                    "full_address": "Silkeborgvej 260, 8230 Åbyhøj",
                    "foreign_address": None,
                    "country_code": "DK",
                    "civil_state": None,
                    "location_code": None,
                    "welcome_letter": ANY,
                    "welcome_letter_sent_at": ANY,
                    "annual_income_estimate": None,
                    "cpr_status": 1,
                },
                {
                    "id": ANY,
                    "load": None,
                    "cpr": person2.cpr,
                    "paused": ANY,
                    "allow_pause": True,
                    "pause_reason": None,
                    "name": "Test Two Magenta",
                    "address_line_1": None,
                    "address_line_2": None,
                    "address_line_3": None,
                    "address_line_4": None,
                    "address_line_5": None,
                    "full_address": "Silkeborgvej 261, 8230 Åbyhøj",
                    "foreign_address": None,
                    "country_code": "DK",
                    "civil_state": None,
                    "location_code": None,
                    "welcome_letter": ANY,
                    "welcome_letter_sent_at": ANY,
                    "annual_income_estimate": None,
                    "cpr_status": 1,
                },
            ],
        )

    @patch(
        "suila.management.commands.get_person_info_from_dafo.Command._get_pitu_client"
    )
    def test_force_flag_for_cpr(self, mock_get_pitu_client: MagicMock):
        mock_get_pitu_client.return_value = self._get_mock_pitu_client()

        person1 = self._create_person(
            "0101709988",
            name="Test 1",
            full_address="TestVej 1337, 1234 Oslo",
            country_code="NO",
        )

        # Invoke & assert
        call_command(
            ManagementCommands.GET_PERSON_INFO_FROM_DAFO,
            cpr=person1.cpr,
            force=True,
        )
        mock_get_pitu_client.return_value.get_person_info.assert_called_once_with(
            "0101709988"
        )

    def test_no_civilstand(self):
        # Test data
        self._create_person("0101709988")

        # Mocking
        person_info = self._mock_get_person_info("0101709988")
        person_info.pop("civilstand")
        self.client_mock.get_person_info.return_value = person_info
        self.client_mock.get_person_info.side_effect = None
        self.pitu_client_mock.from_settings.return_value = self.client_mock

        stdout = StringIO()
        call_command(
            ManagementCommands.GET_PERSON_INFO_FROM_DAFO,
            verbosity=2,
            stdout=stdout,
            stderr=StringIO(),
        )

        self.assertIn('no "civilstand" in person_data', stdout.getvalue())

    def test_no_first_name(self):
        # Test data
        self._create_person("0101709988")

        # Mocking
        person_info = self._mock_get_person_info("0101709988")
        person_info.pop("fornavn")
        self.client_mock.get_person_info.return_value = person_info
        self.client_mock.get_person_info.side_effect = None
        self.pitu_client_mock.from_settings.return_value = self.client_mock

        stdout = StringIO()
        call_command(
            ManagementCommands.GET_PERSON_INFO_FROM_DAFO,
            verbosity=2,
            stdout=stdout,
            stderr=StringIO(),
        )
        self.assertIn('no "fornavn" and "efternavn" in person_data', stdout.getvalue())

    def test_no_last_name(self):
        # Test data
        self._create_person("0101709988")

        # Mocking
        person_info = self._mock_get_person_info("0101709988")
        person_info.pop("efternavn")
        self.client_mock.get_person_info.return_value = person_info
        self.client_mock.get_person_info.side_effect = None
        self.pitu_client_mock.from_settings.return_value = self.client_mock

        stdout = StringIO()
        call_command(
            ManagementCommands.GET_PERSON_INFO_FROM_DAFO,
            verbosity=2,
            stdout=stdout,
            stderr=StringIO(),
        )
        self.assertIn('no "fornavn" and "efternavn" in person_data', stdout.getvalue())

    @patch(
        "suila.management.commands."
        "get_updated_person_info_from_dafo.Command._get_pitu_client"
    )
    def test_get_updated_since(self, mock_get_pitu_client: MagicMock):
        mock_get_pitu_client.return_value = self._get_mock_pitu_client()
        person1 = self._create_person(
            "0101709988",
            name="Test One Magenta",
            full_address="Silkeborgvej 260, 8230 Åbyhøj",
            country_code="DK",
        )
        person2 = self._create_person(
            "0102808877",
            name="Test Two Magenta",
            full_address="Silkeborgvej 260, 8230 Åbyhøj",
            country_code="DK",
        )
        JobLog.objects.filter(
            name=ManagementCommands.GET_UPDATED_PERSON_INFO_FROM_DAFO
        ).delete()
        last_run = JobLog.objects.create(
            name=ManagementCommands.GET_UPDATED_PERSON_INFO_FROM_DAFO,
            status=StatusChoices.SUCCEEDED,
        )
        last_run.runtime = timezone.now() - timedelta(
            days=1
        )  # runtime has auto_now_add=True, so we can't set it in create()
        last_run.save()
        call_command(
            ManagementCommands.GET_UPDATED_PERSON_INFO_FROM_DAFO,
        )
        mock_get_pitu_client.return_value.get_person_info.assert_called_with(
            person1.cpr
        )
        self.assertNotIn(
            call(person2.cpr),
            mock_get_pitu_client.return_value.get_person_info.mock_calls,
        )

    # PRIVATE helper methods
    def _get_mock_pitu_client(self) -> MagicMock:
        mock_get_person_info = MagicMock(
            side_effect=GetPersonInfoFromDAFO._mock_get_person_info
        )
        mock_get_subscription_results = MagicMock(
            side_effect=GetPersonInfoFromDAFO._mock_get_subscription_results
        )
        mock_pitu_client = MagicMock(
            get_person_info=mock_get_person_info,
            get_subscription_results=mock_get_subscription_results,
        )
        return mock_pitu_client

    def _create_person(self, cpr: str, **kwargs):
        return Person.objects.create(cpr=cpr, **kwargs)

    @staticmethod
    def _mock_get_subscription_results(last_update_time: datetime | None) -> Set[str]:
        updated = set()
        if last_update_time < timezone.now() - timedelta(hours=12):
            updated.add("0101709988")
        if last_update_time < timezone.now() - timedelta(days=1, hours=12):
            updated.add("0102808877")
        return updated

    @staticmethod
    def _mock_get_person_info(cpr: str) -> Dict[str, Any]:
        match (cpr):
            case "0101709988":
                return {
                    "civilstand": None,
                    "fornavn": "Test One",
                    "efternavn": "Magenta",
                    "adresse": "Silkeborgvej 260",
                    "bynavn": "Åbyhøj",
                    "postnummer": "8230",
                    "udlandsadresse": None,
                    "landekode": "DK",
                    "statuskode": 1,  # 1="bopæl i Danmark"
                }
            case "0102808877":
                return {
                    "civilstand": None,
                    "fornavn": "Test Two",
                    "efternavn": "Magenta",
                    "adresse": "Silkeborgvej 261",
                    "bynavn": "Åbyhøj",
                    "postnummer": "8230",
                    "udlandsadresse": None,
                    "landekode": "DK",
                    "statuskode": 1,  # 1="bopæl i Danmark"
                }
            case "0103907766":
                return {
                    "civilstand": None,
                    "fornavn": "Test Three",
                    "efternavn": "Magenta",
                    "adresse": "Silkeborgvej 262",
                    "bynavn": "Åbyhøj",
                    "postnummer": "8230",
                    "udlandsadresse": None,
                    "landekode": "DK",
                    "statuskode": 70,  # 70="forsvundet"
                }
            case "0104906655":
                return {
                    "civilstand": None,
                    "fornavn": "Test Four",
                    "efternavn": "Magenta",
                    "adresse": "Silkeborgvej 263",
                    "bynavn": "Åbyhøj",
                    "postnummer": "8230",
                    "udlandsadresse": None,
                    "landekode": "DK",
                    "statuskode": 90,  # 90="død"
                }


class CreateApiGroup(TestCase):
    def test_create_api_group(self):
        call_command("create_api_group", "api")
        api_group = Group.objects.get(name="api")

        permissions = [p.codename for p in api_group.permissions.all()]
        self.assertIn("view_person", permissions)
        self.assertIn("view_year", permissions)
        self.assertIn("view_personyear", permissions)
        self.assertIn("view_personmonth", permissions)
        self.assertEqual(len(permissions), 4)


class GenerateFinalSettlements(BaseTestCase):
    def test_generate_final_settlements(self):
        SuilaEboksMessage.objects.all().delete()
        for person_year in PersonYear.objects.filter(year__year=2024):
            AnnualIncome.objects.create(
                person_year=person_year,
                account_tax_result=Decimal(130000),
                salary=random.randint(65000, 500000),
            )
            person_year.person.full_address = "Nuussuaq 3, Nuussuaq"
            person_year.save()

        call_command("generate_final_settlements", "2024")
        num_of_final_settlements = FinalSettlement.objects.count()
        call_command("generate_final_settlements", "2024")
        self.assertEqual(FinalSettlement.objects.count(), num_of_final_settlements)
        call_command("generate_final_settlements", "2024", force_recreate=True)
        self.assertEqual(FinalSettlement.objects.count(), 2 * num_of_final_settlements)

    def test_generate_final_settlements_for_ids(self):
        SuilaEboksMessage.objects.all().delete()
        for person_year in PersonYear.objects.filter(year__year=2024):
            AnnualIncome.objects.create(
                person_year=person_year,
                account_tax_result=Decimal(130000),
                salary=random.randint(65000, 500000),
            )
            person_year.person.full_address = "Nuussuaq 3, Nuussuaq"
            person_year.save()
        call_command(
            "generate_final_settlements", "2024", ids=[Person.objects.last().pk]
        )
        self.assertEqual(FinalSettlement.objects.count(), 1)
        self.assertEqual(
            FinalSettlement.objects.first().annual_income.person_year.person.pk,
            Person.objects.last().pk,
        )

    def test_generate_final_settlements_without_person_months(self):
        """
        A final settlement should also be generateable for a person without person
        months
        """
        SuilaEboksMessage.objects.all().delete()
        person_years = PersonYear.objects.filter(year__year=2024)
        for person_year in person_years:
            AnnualIncome.objects.create(
                person_year=person_year,
                account_tax_result=Decimal(130000),
                salary=random.randint(65000, 500000),
            )
            person_year.person.full_address = "Nuussuaq 3, Nuussuaq"
            person_year.person.save()

        # Remove all months for one of the person years only, so we can verify
        # that the remaining ones are still handled.
        skipped_person_year = person_years.first()
        skipped_person_year.personmonth_set.all().delete()

        with self.assertLogs(
            "suila.management.commands.generate_final_settlements",
            level=logging.DEBUG,
        ) as logs:
            call_command("generate_final_settlements", "2024")

        self.assertIn(
            f"Generated {person_years.count()} final settlements",
            logs.output[-1],
        )
        # The person year without months is NOT skipped
        self.assertTrue(
            FinalSettlement.objects.filter(
                annual_income__person_year=skipped_person_year
            ).exists()
        )
        # ... while every other person year gets exactly one final settlement.
        for person_year in person_years.exclude(pk=skipped_person_year.pk):
            self.assertEqual(
                FinalSettlement.objects.filter(
                    annual_income__person_year=person_year
                ).count(),
                1,
            )


class ExportFinalSettlementsToPrismeTest(BaseTestCase):
    @patch(
        "suila.integrations.prisme.final_settlements."
        "FinalSettlementExport.export_batches"
    )
    def test_command_invokes_export(self, mock_export_batches):
        call_command(
            "export_final_settlements_to_prisme",
            posting_date=date.today(),
            payment_date=date.today() + relativedelta(days=1),
        )
        self.assertTrue(mock_export_batches.called)

    def test_command_fails_on_current_year(self):
        with self.assertRaises(CommandError):
            call_command(
                "export_final_settlements_to_prisme",
                year=date.today().year,
                posting_date=date.today(),
                payment_date=date.today() + relativedelta(days=1),
            )


class ExportHelpPackageBenefitsToPrismeTest(BaseTestCase):
    @patch(
        "suila.integrations.prisme.help_package_benefits."
        "HelpPackageBenefitExport.export_batches"
    )
    def test_command_invokes_export(self, mock_export_batches):
        call_command(
            "export_help_package_benefits_to_prisme",
            posting_date=date.today(),
            payment_date=date.today() + relativedelta(days=1),
        )
        self.assertTrue(mock_export_batches.called)

    def test_command_fails_on_current_year(self):
        with self.assertRaises(CommandError):
            call_command(
                "export_help_package_benefits_to_prisme",
                year=date.today().year,
                posting_date=date.today(),
                payment_date=date.today() + relativedelta(days=1),
            )


class SortSub100KTest(BaseTestCase):
    def setUp(self):
        Year.objects.create(year=2026)
        Year.objects.create(year=2025)
        p1 = Person.objects.create(
            cpr="1011970579",
        )
        p2 = Person.objects.create(
            cpr="1111970579",
        )
        py1 = PersonYear.objects.create(
            person=p1,
            year=Year.objects.get(year=2026),
        )
        py2 = PersonYear.objects.create(
            person=p2,
            year=Year.objects.get(year=2026),
        )
        py3 = PersonYear.objects.create(
            person=p2,
            year=Year.objects.get(year=2025),
        )
        TaxInformationPeriod.objects.create(
            person_year=py1,
            start_date=datetime(2025, 1, 1, 1, 1, 1),
            end_date=datetime(2028, 1, 1, 1, 1, 1),
            tax_scope="LIM",
        )
        TaxInformationPeriod.objects.create(
            person_year=py2,
            start_date=datetime(2025, 1, 1, 1, 1, 1),
            end_date=datetime(2028, 1, 1, 1, 1, 1),
            tax_scope="FULL",
        )
        TaxInformationPeriod.objects.create(
            person_year=py3,
            start_date=datetime(2025, 1, 1, 1, 1, 1),
            end_date=datetime(2028, 1, 1, 1, 1, 1),
            tax_scope="FULL",
        )
        pm1 = PersonMonth.objects.create(
            person_year=py1,
            month=2,
            has_paid_b_tax=False,
            import_date=datetime.now(),
        )
        pm2 = PersonMonth.objects.create(
            person_year=py2,
            month=1,
            has_paid_b_tax=False,
            import_date=datetime.now(),
        )
        pm3 = PersonMonth.objects.create(
            person_year=py2,
            month=2,
            has_paid_b_tax=True,
            import_date=datetime.now(),
        )
        pm4 = PersonMonth.objects.create(
            person_year=py3,
            month=11,
            has_paid_b_tax=True,
            import_date=datetime.now(),
        )
        AnnualIncome.objects.create(
            person_year=py3,
            other_b_income=Decimal("50"),
        )
        MonthlyIncomeReport.objects.create(
            person_month=pm1,
            salary_income=Decimal("10000"),
        )
        MonthlyIncomeReport.objects.create(
            person_month=pm2,
            salary_income=Decimal("10000"),
        )
        MonthlyIncomeReport.objects.create(
            person_month=pm3,
            salary_income=Decimal("0"),
        )
        MonthlyIncomeReport.objects.create(
            person_month=pm4,
            salary_income=Decimal("0"),
        )
        PersonYearAssessment.objects.create(
            person_year=py2, other_b_income=Decimal("60000")
        )
        Path("/upload/Uddannelsesstøtte").mkdir(parents=True, exist_ok=True)
        with open("/upload/Uddannelsesstøtte/testfile.csv", "w") as file:
            file.write("-;TAX_YEAR;MOUNTH;CPR;BELOEB\n")
            file.write(f"EduSup;2026;1;{py2.person.cpr};500")

    def test_command(self):
        call_command("73378_sort_sub_100_000")
        df = pd.read_csv("/upload/IncomeSum.csv", sep=";")
        # Only person2 should have an IncomeTotal = 15550
        self.assertEqual(df.at[0, "IncomeTotal"], 10000 + 60000 / 12 + 500 + 50)
        # Cleanup
        Path("/upload/Uddannelsesstøtte/testfile.csv").unlink(missing_ok=True)
        Path("/upload/IncomeSum.csv").unlink(missing_ok=True)
        Path("/upload/Uddannelsesstøtte").rmdir()

    def test_command_without_annualincome(self):
        AnnualIncome.objects.get(
            person_year__person__cpr="1111970579",
            person_year__year=2025,
        ).delete()

        call_command("73378_sort_sub_100_000")
        df = pd.read_csv("/upload/IncomeSum.csv", sep=";")
        # Only person2 should have an IncomeTotal = 15500
        self.assertEqual(df.at[0, "IncomeTotal"], 10000 + 60000 / 12 + 500)
        # Cleanup
        Path("/upload/Uddannelsesstøtte/testfile.csv").unlink(missing_ok=True)
        Path("/upload/IncomeSum.csv").unlink(missing_ok=True)
        Path("/upload/Uddannelsesstøtte").rmdir()
