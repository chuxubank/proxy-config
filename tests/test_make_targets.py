import shlex, subprocess, unittest

recipe = lambda t, *v: shlex.split(subprocess.check_output(["make", "-s", "-n", t, *v], text=True).strip())


class MakeTargets(unittest.TestCase):
    def test_guest_filters_and_vps_static_inventory(self):
        for target in ("openwrt", "openwrt-wan", "openwrt-upgrade"):
            argv = recipe(target, "TAGS=service", "SKIP_TAGS=install")
            self.assertEqual((argv[argv.index("--tags") + 1], argv[argv.index("--skip-tags") + 1]), ("service", "install"))
            self.assertNotIn("--inventory", argv)
        for target in ("server", "pull", "reload"):
            argv = recipe(target, "LIMIT=bwg-cn2-gia")
            self.assertEqual((argv[argv.index("--inventory") + 1], argv[argv.index("--limit") + 1]), ("inventory.yml", "bwg-cn2-gia"))


if __name__ == "__main__":
    unittest.main()
