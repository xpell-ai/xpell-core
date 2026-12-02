import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import release


class VaultBindingTests(unittest.TestCase):
    def setUp(self):
        self.document = {"fullName":"example-user/custody","repositoryId":144,"ownerId":312,"nonce":"f"*64}
        self.raw = json.dumps(self.document,indent=2)
        self.pin = release.digest(json.dumps(self.document,sort_keys=True,separators=(",",":")).encode())
        self.token = "installation-fixture"
        self.repo = {"full_name":self.document["fullName"],"id":144,"private":True,
                     "owner":{"login":"example-user","id":312,"type":"User"}}
        self.listing = {"total_count":1,"repositories":[self.repo]}

    def verify(self, *, result=None):
        data = json.dumps(self.listing if result is None else result).encode()
        with patch("release.read",return_value=data):
            return release.verify_vault_binding(self.raw,self.token,self.pin)

    def test_exact_private_repo_and_single_installation_scope_allow_pinned_reads(self):
        with patch("release.read",side_effect=[json.dumps(self.listing).encode(),b"index",b"archive"]) as read:
            vault = release.verify_vault_binding(self.raw,self.token,self.pin)
            self.assertEqual(vault,"example-user/custody")
            self.assertEqual(release.vault_file(vault,"b"*40,"index.json",self.token,500),b"index")
            self.assertEqual(release.vault_file(vault,"b"*40,"archives/test.tgz",self.token,100),b"archive")
        self.assertEqual([call.args[0] for call in read.call_args_list],[
            "https://api.github.com/installation/repositories?per_page=2",
            "https://api.github.com/repos/example-user/custody/contents/index.json?ref="+"b"*40,
            "https://api.github.com/repos/example-user/custody/contents/archives/test.tgz?ref="+"b"*40,
        ])
        self.assertTrue(all(call.args[1]=="api.github.com" and
                            call.args[3]["Authorization"]=="Bearer "+self.token for call in read.call_args_list))

    def test_wrong_binding_never_contacts_github(self):
        values = {"fullName":"another-user/custody","repositoryId":145,"ownerId":313,"nonce":"e"*64}
        with patch("release.read") as read:
            for field,value in values.items():
                with self.subTest(field=field), self.assertRaisesRegex(release.StopRelease,"protected binding"):
                    release.verify_vault_binding(json.dumps({**self.document,field:value}),self.token,self.pin)
            read.assert_not_called()

    def test_malformed_fields_empty_token_and_missing_pin_fail_before_network(self):
        with patch("release.read") as read:
            for raw,token,pin in (
                (None,self.token,self.pin), ("["*2048,self.token,self.pin), ("{",self.token,self.pin),
                (json.dumps({**self.document,"repositoryId":True}),self.token,self.pin),
                (json.dumps({**self.document,"fullName":"example-user/.."}),self.token,self.pin),
                (json.dumps({**self.document,"ownerId":-1}),self.token,self.pin),
                (self.raw,None,self.pin), (self.raw,self.token,None),
            ):
                with self.assertRaises(release.StopRelease):
                    release.verify_vault_binding(raw,token,pin)
            read.assert_not_called()

    def test_token_with_multiple_repositories_or_no_repositories_is_rejected(self):
        for count,repos in ((2,[self.repo,self.repo]), (2,[self.repo]), (0,[]), (1,[self.repo,self.repo])):
            with self.subTest(count=count,entries=len(repos)),                  self.assertRaisesRegex(release.StopRelease,"exactly one repository"):
                self.verify(result={"total_count":count,"repositories":repos})

    def test_live_repo_visibility_owner_and_identity_must_match(self):
        for changes in ({"private":False}, {"id":145}, {"full_name":"example-user/replacement"},
                        {"owner":{"login":"example-user","id":313,"type":"User"}},
                        {"owner":{"login":"example-user","id":312,"type":"Organization"}},
                        {"owner":{"login":"another-user","id":312,"type":"User"}}):
            with self.subTest(changes=changes), self.assertRaisesRegex(release.StopRelease,"approved private vault"):
                self.verify(result={"total_count":1,"repositories":[{**self.repo,**changes}]})

    def test_denied_installation_read_cannot_reach_custody_files(self):
        with patch("release.read",side_effect=release.StopRelease("api.github.com returned HTTP 403")) as read:
            with self.assertRaisesRegex(release.StopRelease,"HTTP 403"):
                release.verify_vault_binding(self.raw,self.token,self.pin)
        read.assert_called_once()
        self.assertIn("/installation/repositories?",read.call_args.args[0])

    def test_disabled_worker_stops_before_binding_or_network(self):
        with tempfile.TemporaryDirectory() as scratch:
            config = Path(scratch)/"approval.json"
            config.write_text('{"releaseEnabled":false}')
            with patch("release.verify_vault_binding") as binding, patch("release.read") as read:
                with self.assertRaisesRegex(release.StopRelease,"publication is disabled"):
                    release.worker(config,{},{})
                binding.assert_not_called()
                read.assert_not_called()


if __name__ == "__main__":
    unittest.main()
