import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"
os.environ.setdefault("SECRET_KEY", "readme-image-tests")

import main


class ReadmeImageTests(unittest.TestCase):
    def test_resolves_repo_relative_and_github_blob_images(self):
        content = (
            "![Dashboard](/images/dashboard.png)\n"
            '<img src="https://github.com/acme/demo/blob/main/docs/flow.jpg" alt="Flow">'
        )

        images = main.parse_readme_images(content, "acme", "demo", "main")

        self.assertEqual(
            images,
            [
                {
                    "url": "https://raw.githubusercontent.com/acme/demo/main/images/dashboard.png",
                    "alt": "Dashboard",
                },
                {
                    "url": "https://raw.githubusercontent.com/acme/demo/main/docs/flow.jpg",
                    "alt": "Flow",
                },
            ],
        )

    def test_deduplicates_images_and_rejects_external_hosts(self):
        content = (
            "![one](screenshots/app.png)\n"
            "![duplicate](screenshots/app.png)\n"
            "![external](https://example.com/image.png)"
        )

        images = main.parse_readme_images(content, "acme", "demo", "main")

        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["url"], "https://raw.githubusercontent.com/acme/demo/main/screenshots/app.png")

    def test_limits_readme_candidates(self):
        content = "\n".join(f"![image {i}](screenshots/{i}.png)" for i in range(15))

        images = main.parse_readme_images(content, "acme", "demo", "main")

        self.assertEqual(len(images), 12)


if __name__ == "__main__":
    unittest.main()
