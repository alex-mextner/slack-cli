"""The private maintenance server runs no plugins while the import writes and edits history."""
from pathlib import Path
import unittest

from slack_cli import server_import


class MaintenanceServerConfiguration(unittest.TestCase):
    def configuration(self, source):
        return server_import._local_config(source, Path("/workspace"))

    def test_plugins_never_start_in_the_private_server(self):
        source = {"ServiceSettings": {}, "FileSettings": {},
                  "PluginSettings": {"Enable": True, "AutomaticPrepackagedPlugins": True, "EnableMarketplace": True,
                                     "PluginStates": {"com.example.bridge": {"Enable": True}}}}
        plugins = self.configuration(source)["PluginSettings"]
        self.assertIs(plugins["Enable"], False)
        self.assertIs(plugins["AutomaticPrepackagedPlugins"], False)
        self.assertIs(source["PluginSettings"]["Enable"], True)

    def test_a_configuration_that_is_silent_about_plugins_does_not_leave_them_on_by_default(self):
        plugins = self.configuration({"ServiceSettings": {}, "FileSettings": {}})["PluginSettings"]
        self.assertIs(plugins["Enable"], False)


if __name__ == "__main__":
    unittest.main()
