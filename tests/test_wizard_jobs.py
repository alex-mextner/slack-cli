"""Bounded synthetic checks for reviewed import plans and fresh/resumed exports."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from slack_cli.auth_store import ProfileStore
from slack_cli.auth_http import AuthError
from slack_cli.migration_common import MigrationError
from slack_cli.wizard_jobs import MigrationJobs


class WizardJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="slack-cli-jobs-test-")
        self.root=Path(self.tmp.name)
        self.jobs=MigrationJobs(ProfileStore(self.root/"profiles"),root=self.root/"jobs")
        self.jobs.parameters.update(archive=str(self.root/"source.zip"),source="archive",workspace="TEXAMPLE1",
                                    output=str(self.root/"new.zip"))
        self.jobs.job={"status":"preview","result":{"status":"preview","plan_digest":"reviewed-plan"}}

    def tearDown(self):
        if self.jobs.worker:self.jobs.worker.join(timeout=5)
        self.tmp.cleanup()

    def test_execute_carries_digest_of_reviewed_preview(self):
        summary={"messages":2,"conversations":1,"replies":1,"unavailable":0,"downloaded":1}
        with patch("slack_cli.archive_input.inspect_archive",return_value=summary), patch(
                "slack_cli.auth.ensure",return_value={"access_token":"synthetic"}), patch(
                "slack_cli.importer.import_archive",return_value={"status":"complete"}) as run:
            self.jobs.start("import",{})
            self.jobs.worker.join(timeout=5)
        self.assertEqual(run.call_args.kwargs["expected_plan_digest"],"reviewed-plan")
        self.assertEqual(self.jobs.snapshot()["job"]["status"],"completed")

    def test_an_import_left_running_by_a_wait_that_ran_out_is_pending_not_failed(self):
        summary={"messages":2,"conversations":1,"replies":1,"unavailable":0,"downloaded":1}
        pending=MigrationError("native_import_pending",job_id="job-7",status="in_progress",
                               receipt=str(self.root/"pending.json"))
        with patch("slack_cli.archive_input.inspect_archive",return_value=summary), patch(
                "slack_cli.auth.ensure",return_value={"access_token":"synthetic"}), patch(
                "slack_cli.importer.import_archive",side_effect=pending):
            self.jobs.start("import",{})
            self.jobs.worker.join(timeout=5)
        job=self.jobs.snapshot()["job"]
        self.assertEqual((job["status"],job["error_code"]),("import_pending","native_import_pending"))
        self.assertEqual(job["error_details"]["job_id"],"job-7")
        self.assertIn("Do not start another import",job["error"])
        with self.assertRaisesRegex(ValueError,"Prepare and review"):
            self.jobs.start("import",{})  # only a fresh, reviewed preview can start an import again

    def test_every_other_failure_of_an_import_stays_an_error(self):
        summary={"messages":2,"conversations":1,"replies":1,"unavailable":0,"downloaded":1}
        with patch("slack_cli.archive_input.inspect_archive",return_value=summary), patch(
                "slack_cli.auth.ensure",return_value={"access_token":"synthetic"}), patch(
                "slack_cli.importer.import_archive",side_effect=MigrationError("native_import_failed",job_id="job-8")):
            self.jobs.start("import",{})
            self.jobs.worker.join(timeout=5)
        self.assertEqual(self.jobs.snapshot()["job"]["status"],"error")

    def matched_preview(self):
        self.jobs.job["result"]={"status":"preview","plan_digest":"reviewed-plan",
            "unconfirmed_identity_matches":[{"slack_id":"UEVIL","username":"ceo","email":"ceo@example.invalid"}]}

    def start_import(self,values):
        summary={"messages":2,"conversations":1,"replies":1,"unavailable":0,"downloaded":1}
        with patch("slack_cli.archive_input.inspect_archive",return_value=summary), patch(
                "slack_cli.auth.ensure",return_value={"access_token":"synthetic"}), patch(
                "slack_cli.importer.import_archive",return_value={"status":"complete"}) as run:
            self.jobs.start("import",values)
            self.jobs.worker.join(timeout=5)
        return run

    def test_matches_made_only_by_the_archive_email_must_be_checked_before_import(self):
        self.matched_preview()
        for values in ({},{"confirm_identity_matches":False}):
            with self.subTest(values=values):
                with self.assertRaisesRegex(ValueError,"matched by the archive"):
                    self.jobs.start("import",values)
        with self.assertRaises(ValueError):
            self.jobs.start("import",{"confirm_identity_matches":"yes"})
        self.assertEqual(self.jobs.snapshot()["job"]["status"],"preview")

    def test_checked_matches_are_passed_on_for_that_start_only(self):
        self.matched_preview()
        run=self.start_import({"confirm_identity_matches":True})
        self.assertTrue(run.call_args.kwargs["confirm_identity_matches"])
        self.assertEqual(run.call_args.kwargs["expected_plan_digest"],"reviewed-plan")
        self.assertNotIn("confirm_identity_matches",self.jobs.parameters)
        self.assertNotIn("confirm_identity_matches",(self.jobs.root/"last-job.json").read_text())
        self.matched_preview()
        with self.assertRaises(ValueError):
            self.jobs.start("import",{})

    def private_preview(self):
        self.jobs.job["result"]={"status":"preview","plan_digest":"reviewed-plan","private_channel_additions":[
            {"channel_id":"CPRIV01","channel_name":"launch","target_channel_id":"c"*26,"usernames":["two"]}]}

    def test_people_added_to_existing_private_channels_must_be_checked_before_import(self):
        self.private_preview()
        for values in ({},{"confirm_private_additions":False},{"confirm_identity_matches":True}):
            with self.subTest(values=values):
                with self.assertRaisesRegex(ValueError,"added to private channels"):
                    self.jobs.start("import",values)
        with self.assertRaises(ValueError):
            self.jobs.start("import",{"confirm_private_additions":"yes"})
        self.assertEqual(self.jobs.snapshot()["job"]["status"],"preview")

    def test_checked_additions_are_passed_on_for_that_start_only(self):
        self.private_preview()
        run=self.start_import({"confirm_private_additions":True})
        self.assertTrue(run.call_args.kwargs["confirm_private_additions"])
        self.assertFalse(run.call_args.kwargs["confirm_identity_matches"])
        self.assertNotIn("confirm_private_additions",self.jobs.parameters)
        self.assertNotIn("confirm_private_additions",(self.jobs.root/"last-job.json").read_text())
        self.private_preview()
        with self.assertRaises(ValueError):
            self.jobs.start("import",{})

    def adoption_preview(self):
        self.jobs.job["result"]={"status":"preview","plan_digest":"reviewed-plan","adoption_candidates":[
            {"target_channel_id":"c"*26,"channel_name":"launch"},{"target_channel_id":"d"*26,"channel_name":"ops"}]}

    def test_channels_the_import_would_use_on_a_guess_must_be_checked_before_import(self):
        self.adoption_preview()
        for given in ({},{"confirm_channel_adoption":[]},{"confirm_channel_adoption":["c"*26]},
                      {"confirm_channel_adoption":["c"*26,"d"*26,"e"*26]},{"confirm_identity_matches":True}):
            with self.subTest(given=given):
                with self.assertRaisesRegex(ValueError,"existing channels"):
                    self.jobs.start("import",given)
        for bad in ("yes",[1],["not an id"],["c"*26]*101):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.jobs.start("import",{"confirm_channel_adoption":bad})
        self.assertEqual(self.jobs.snapshot()["job"]["status"],"preview")

    def test_the_checked_channels_are_passed_on_for_that_start_only(self):
        self.adoption_preview()
        run=self.start_import({"confirm_channel_adoption":["d"*26,"c"*26]})
        self.assertEqual(sorted(run.call_args.kwargs["confirm_channel_adoption"]),["c"*26,"d"*26])
        self.assertNotIn("confirm_channel_adoption",self.jobs.parameters)
        self.assertNotIn("confirm_channel_adoption",(self.jobs.root/"last-job.json").read_text())
        self.adoption_preview()
        with self.assertRaises(ValueError):
            self.jobs.start("import",{})

    def test_a_preview_without_such_matches_imports_without_the_check(self):
        run=self.start_import({})
        self.assertFalse(run.call_args.kwargs["confirm_identity_matches"])

    def test_the_check_has_no_effect_on_a_preview(self):
        summary={"messages":2,"conversations":1,"replies":1,"unavailable":0,"downloaded":1}
        self.jobs.parameters["archive"]=str(self.root/"source.zip")
        with patch("slack_cli.archive_input.inspect_archive",return_value=summary), patch(
                "slack_cli.auth.ensure",return_value={"access_token":"synthetic"}), patch(
                "slack_cli.importer.import_archive",return_value={"status":"preview"}) as run:
            self.jobs.start("prepare",{"confirm_identity_matches":True,"confirm_private_additions":True})
            self.jobs.worker.join(timeout=5)
        self.assertFalse(run.call_args.kwargs["confirm_identity_matches"])
        self.assertFalse(run.call_args.kwargs["confirm_private_additions"])

    def test_changed_destination_requires_new_preview(self):
        with self.assertRaises(ValueError):
            self.jobs.start("import",{"server_url":"https://other.example.invalid"})

    def test_operator_preview_cannot_invoke_admin_import(self):
        self.jobs.job["result"]={"status":"requires_operator","requires_operator":True}
        with self.assertRaises(ValueError):
            self.jobs.start("import",{})

    def test_new_export_always_chooses_new_path_and_preserves_old_file(self):
        old=Path(self.jobs.parameters["output"]);old.write_bytes(b"old-archive")
        first=self.jobs.new_export()
        second=self.jobs.new_export()
        self.assertNotEqual(first["output"],second["output"])
        self.assertNotEqual(first["output"],str(old))
        self.assertEqual(first["archive"],"")
        self.assertEqual(old.read_bytes(),b"old-archive")

    def test_initial_archive_takes_precedence_over_old_completed_job(self):
        self.jobs._persist()
        selected=self.root/"selected.zip"
        restored=MigrationJobs(self.jobs.store,root=self.root/"jobs",initial_archive=selected)
        self.assertEqual(restored.parameters["archive"],str(selected))

    def test_handoff_uses_explicit_destination_without_starting_native_import(self):
        response={"status":"transferred","bytes":197,"remote_archive":"/private/source.zip",
                  "server_command":"slack-cli server-import /private/source.zip","requires_operator":True}
        with patch("slack_cli.transfer.transfer_archive",return_value=response) as transfer, patch(
                "slack_cli.importer.import_archive") as native:
            self.jobs.start("handoff",{"ssh_host":"operator.example.invalid","ssh_user":"operator",
                                      "ssh_port":22222,"ssh_directory":"/private/drop"})
            self.jobs.worker.join(timeout=5)
        self.assertEqual(transfer.call_args.kwargs["host"],"operator.example.invalid")
        self.assertEqual(transfer.call_args.kwargs["directory"],"/private/drop")
        self.assertEqual(self.jobs.snapshot()["job"]["status"],"transferred")
        native.assert_not_called()

    def test_completed_export_is_visible_when_destination_login_expired(self):
        credential={"workspace_id":"TEXAMPLE1","user_id":"UOWNER01","access_token":"synthetic"}
        summary={"messages":1,"conversations":1,"replies":0,"unavailable":0,"downloaded":0}
        def exported(workspace,scope,output,**kwargs):
            output.write_bytes(b"synthetic completed export fixture")
            return {"archive":str(output),"export_state":"complete","messages":1}
        with patch("slack_cli.exporter.export",side_effect=exported), patch(
                "slack_cli.archive_input.inspect_archive",return_value=summary), patch(
                "slack_cli.auth.ensure",side_effect=[credential,AuthError("Connect Mattermost again")]):
            self.jobs.start("prepare",{"archive":"","source":"slack"})
            self.jobs.worker.join(timeout=5)
        state=self.jobs.snapshot()
        self.assertEqual(state["job"]["status"],"error")
        self.assertEqual(state["job"]["archive"],state["parameters"]["output"])
        self.assertTrue(Path(state["job"]["archive"]).is_file())
        # The failure names the preview, and the finished archive is reported as complete.
        self.assertTrue(state["job"]["archive_ready"])
        self.assertEqual(state["job"]["summary"]["messages"],1)
        self.assertIn("Connect Mattermost again",state["job"]["error"])
        self.assertEqual((state["parameters"]["source"],state["parameters"]["archive"]),
                         ("archive",state["parameters"]["output"]))

    def test_a_failed_preview_of_a_saved_archive_does_not_claim_an_export(self):
        summary={"messages":1,"conversations":1,"replies":0,"unavailable":0,"downloaded":0}
        with patch("slack_cli.archive_input.inspect_archive",return_value=summary), patch(
                "slack_cli.auth.ensure",side_effect=AuthError("Connect Mattermost again")):
            self.jobs.start("prepare",{})
            self.jobs.worker.join(timeout=5)
        job=self.jobs.snapshot()["job"]
        self.assertEqual(job["status"],"error")
        self.assertNotIn("archive_ready",job)

    def test_an_export_that_failed_is_not_reported_as_ready(self):
        credential={"workspace_id":"TEXAMPLE1","user_id":"UOWNER01","access_token":"synthetic"}
        with patch("slack_cli.exporter.export",side_effect=RuntimeError("Slack is unavailable")), patch(
                "slack_cli.auth.ensure",return_value=credential):
            self.jobs.start("prepare",{"archive":"","source":"slack"})
            self.jobs.worker.join(timeout=5)
        job=self.jobs.snapshot()["job"]
        self.assertEqual(job["status"],"error")
        self.assertNotIn("archive_ready",job)

    def test_private_resume_state_omits_provider_credentials(self):
        self.jobs.job["result"]={"access_token":"synthetic-private","refresh_token":"synthetic-refresh"}
        self.jobs._persist()
        text=(self.jobs.root/"last-job.json").read_text()
        self.assertNotIn("synthetic-private",text)
        self.assertNotIn("synthetic-refresh",text)

if __name__=="__main__":
    unittest.main()
