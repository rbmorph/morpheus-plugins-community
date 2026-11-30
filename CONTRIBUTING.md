# Submitting a plugin

Anyone can submit a Morpheus plugin to be listed on the site. Submissions are checked automatically and then reviewed by a maintainer before they appear.

## Requirements

- The plugin's GitHub repository is **public**.
- Its latest **GitHub release** has the plugin `.jar` attached, built from the source in the repository at that release's tag.
- The jar's `META-INF/MANIFEST.MF` has a `Plugin-Class` entry, as every Morpheus plugin does.
- Optional: a PNG or JPG logo at a direct `https://` link. SVG isn't accepted.

## How to submit

1. On the site, click **+ Submit a plugin**. This opens a short form as a GitHub issue; you need a GitHub account.
2. Fill in the repository, name, description, tags and icon, and submit.
3. Within a few minutes, a comment on the issue shows the results of the automated checks.
   - **❌ Failed:** fix what's listed, then edit the issue (or publish a new release and edit the issue) to run the checks again.
   - **✅ Passed:** a maintainer reviews the plugin. They may ask questions on the issue.
4. When it's approved, the plugin is added to the site and the issue closes.

## What the automated checks look at

Nothing in your repository is built or run. The checks only read files:

- The repository is public, has a license, and has a release with a `.jar`.
- The jar is a valid Morpheus plugin, and its classes match the packages in your source. Classes from well-known libraries are allowed.
- The source at the release tag, and the compiled classes in the jar, are searched for things a reviewer should look at: running system commands, loading code at runtime, decoding hidden data, raw sockets, system files, public IP addresses, external hosts, and downloads in build scripts.
- The jar and source are scanned with ClamAV.
- If your release workflow uses [`actions/attest-build-provenance`](https://github.com/actions/attest-build-provenance), the jar's build provenance is verified. This is optional, but it proves the jar was built from your repository and makes review easier.

A flagged pattern isn't a rejection. Plugins often need to make network calls or handle credentials. The reviewer checks that each one is explained by what the plugin does.

## Updates

The site offers the exact release file that was reviewed, identified by its SHA-256 hash. Once a week, the site checks for new releases of listed plugins and opens a **Plugin update** issue for each. The update goes through the same checks and review. Until it's approved, the site keeps offering the previously reviewed version.

## Disclaimer

The site isn't affiliated with HPE or Morpheus. Plugins are used at your own risk, and a review can't guarantee a plugin is safe.
