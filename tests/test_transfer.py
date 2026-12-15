"""Synthetic local receiver tests; never create Mattermost posts or network sessions."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from slack_cli.transfer import destination,receiver_command,TransferError
from slack_cli.transfer_protocol import RECEIVER_SCRIPT


class TransferProtocolTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="slack-cli-transfer-test-")
        self.directory=Path(self.tmp.name)/"private-drop"
        self.data=b"synthetic archive fixture only"
        self.digest=hashlib.sha256(self.data).hexdigest()
        self.filename="slack-archive-"+self.digest+".zip"

    def tearDown(self):
        self.tmp.cleanup()

    def receive(self,data=None):
        result=subprocess.run(["sh","-c",RECEIVER_SCRIPT,"slack-cli-receive",str(self.directory),
                               self.filename,str(len(self.data)),self.digest],
                              input=self.data if data is None else data,capture_output=True)
        return result,[json.loads(line) for line in result.stdout.splitlines()]

    def test_stream_is_verified_and_published_privately(self):
        process,reply=self.receive()
        self.assertEqual(process.returncode,0)
        self.assertEqual([item["status"] for item in reply],["ready","verified"])
        target=self.directory/self.filename
        self.assertEqual(target.read_bytes(),self.data)
        self.assertEqual(target.stat().st_mode&0o777,0o600)
        self.assertEqual(self.directory.stat().st_mode&0o777,0o700)

    def test_repeating_same_archive_preserves_existing_file(self):
        self.receive()
        before=(self.directory/self.filename).stat()
        process,reply=self.receive()
        self.assertEqual(process.returncode,0)
        self.assertEqual(reply[0]["status"],"already_present")
        self.assertEqual((self.directory/self.filename).stat().st_ino,before.st_ino)

    def test_conflicting_existing_file_is_never_overwritten(self):
        self.directory.mkdir(mode=0o700)
        target=self.directory/self.filename
        target.write_bytes(b"preserve this fixture");target.chmod(0o600)
        process,reply=self.receive()
        self.assertNotEqual(process.returncode,0)
        self.assertEqual(reply[-1]["code"],"destination_exists")
        self.assertEqual(target.read_bytes(),b"preserve this fixture")

    def test_short_upload_leaves_no_archive_or_temporary_file(self):
        process,reply=self.receive(b"short")
        self.assertNotEqual(process.returncode,0)
        self.assertEqual(reply[-1]["code"],"size_mismatch")
        self.assertEqual(list(self.directory.iterdir()),[])

    def test_shared_directory_is_rejected(self):
        self.directory.mkdir(mode=0o755)
        self.directory.chmod(0o755)
        process,reply=self.receive()
        self.assertNotEqual(process.returncode,0)
        self.assertEqual(reply[-1]["code"],"directory_must_be_private")

    def test_ssh_uses_known_hosts_and_never_forwards_agent(self):
        target=destination("configured-server","operator",22222,"/private/Glide archive")
        command=receiver_command(target,self.filename,len(self.data),self.digest)
        self.assertIn("StrictHostKeyChecking=yes",command)
        self.assertIn("ForwardAgent=no",command)
        self.assertIn("BatchMode=yes",command)

    def test_configured_alias_inherits_port_when_cli_option_is_absent(self):
        from slack_cli.cli import parser
        from slack_cli.wizard_jobs import MigrationJobs

        args=parser().parse_args(["handoff","fixture.zip","--ssh-host","configured-server",
                                  "--remote-dir","/private/drop"])
        self.assertIsNone(args.ssh_port)
        jobs=MigrationJobs(object(),root=Path(self.tmp.name)/"wizard")
        self.assertIsNone(jobs.parameters["ssh_port"])
        target=destination(args.ssh_host,args.ssh_user,args.ssh_port,args.remote_dir)
        command=receiver_command(target,self.filename,len(self.data),self.digest)
        self.assertNotIn("-p",command)
        self.assertEqual(command[-2],"configured-server")

    def test_explicit_port_overrides_configured_alias(self):
        from slack_cli.cli import parser

        args=parser().parse_args(["handoff","fixture.zip","--ssh-host","configured-server",
                                  "--ssh-port","22222","--remote-dir","/private/drop"])
        target=destination(args.ssh_host,args.ssh_user,args.ssh_port,args.remote_dir)
        command=receiver_command(target,self.filename,len(self.data),self.digest)
        self.assertEqual(command[command.index("-p")+1],"22222")
        for port in (1,65535):
            with self.subTest(port=port):
                self.assertEqual(destination("configured-server","",port,"/private/drop")["port"],port)

    def test_invalid_explicit_ports_are_rejected_without_starting_ssh(self):
        for port in (0,65536,-1,22.5,True,"not-a-port"):
            with self.subTest(port=port):
                with self.assertRaises(TransferError):
                    destination("configured-server","",port,"/private/drop")

    def test_receipt_commands_run_server_import_as_root(self):
        from slack_cli.transfer import _receipt
        target=destination("configured-server","operator",None,"/private/drop")
        receipt=_receipt(Path("slack.zip"),target,{"status":"verified","sha256":self.digest,
                         "bytes":len(self.data)},self.digest,len(self.data),"glide-vc","/tmp/ssh.log")
        remote=str(Path("/private/drop")/self.filename)
        self.assertEqual(receipt["server_command"],'sudo "$HOME/.local/bin/slack-cli" server-import '+remote+" --team glide-vc")
        self.assertEqual(receipt["server_execute_command"],
                         receipt["server_command"]+" --execute --plan-digest DIGEST_FROM_THE_PREVIEW")
        self.assertTrue(receipt["operator_ssh_command"].endswith(
            "'sudo \"$HOME/.local/bin/slack-cli\" server-import "+remote+" --team glide-vc'"))

    def test_invalid_host_is_rejected_before_starting_ssh(self):
        with self.assertRaises(TransferError):
            destination("host;unexpected-command","operator",22,"/private/drop")

if __name__=="__main__":
    unittest.main()
