# Morpheus Community Plugins

A simple static site that lists community Morpheus plugins as cards, each with an icon, tags, version, a **Download** button for the latest release and a **Repo** button that opens the GitHub project. A disclaimer at the top and bottom of the page says the site isn't affiliated with HPE or Morpheus. Everything shown comes from `plugins.json`, so you don't need to touch any code to add a plugin.

## Files

| File | What it does |
|---|---|
| `plugins.json` | **The only file you normally edit.** The list of plugins. |
| `icons/` | Put plugin logos here (SVG, PNG or JPG). |
| `index.html`, `style.css`, `app.js` | The site itself. |
| `.nojekyll` | Tells GitHub Pages to serve the files as they are. |
| `.github/ISSUE_TEMPLATE/submit-plugin.yml` | The **Submit a plugin** form. |
| `.github/workflows/` | Checks submissions, publishes approved ones, and looks for updates weekly. |
| `scripts/plugin_review.py` | The checks the workflows run. |
| `CONTRIBUTING.md` | The guide for people submitting plugins. |

## Host it on GitHub Pages

1. Create a new repository on GitHub (for example `morpheus-plugins`). It needs to be **public** on a free plan.
2. Upload all of these files to the root of the repo (**Add file → Upload files**, then drag in the folder contents, `icons/` included).
3. Go to **Settings → Pages**. Under *Build and deployment*, set **Source** to *Deploy from a branch*, choose **main** and **/ (root)**, then click **Save**.
4. After a minute or so, the site is live at `https://<your-username>.github.io/<repo-name>/`.

Each later commit to `main` republishes the site automatically.

## Add a plugin

1. **Add an icon:** open the `icons/` folder on GitHub, then **Add file → Upload files**. Square or wide logos around 200px work well. SVG looks sharpest.
2. **Add an entry:** open `plugins.json`, click the pencil (edit) icon, and add a block inside `"items": [ ... ]`:

```json
{
  "name": "My Cool Plugin",
  "github": "https://github.com/my-org/morpheus-cool-plugin",
  "icon": "icons/cool.svg",
  "version": "auto",
  "tags": ["plugin", "cloud"],
  "description": "Optional one-line description."
}
```

Put a comma between entries, but not after the last one. Commit, and the site updates.

### Fields

| Field | Required | Notes |
|---|---|---|
| `name` | yes | Card title. Cards are sorted by name. |
| `github` | yes | Repo URL. The **Repo** button and the plugin name link here. |
| `icon` | no | Path like `icons/x.svg`, or any full image URL. If omitted, the GitHub owner's avatar is used. |
| `version` | no | Text such as `"v1.2.0"`, or `"auto"` to show the repo's latest GitHub release (or its highest version tag if it has no releases). |
| `download` | no | Leave it out and **Download** downloads the latest release's file: its `.zip` if it has one, otherwise its `.jar`. Set it to `"source"` to download the release's source code zip instead, or to a full URL to always download that file. |
| `tags` | no | List of tags. Clicking a tag filters by it. |
| `description` | no | Short text under the title. |
| `sha256`, `reviewed`, `reviewedBy`, `submittedBy` | no | Set automatically for approved submissions. An entry with `sha256` is pinned to its reviewed release and gets weekly update checks. |

**About `"version": "auto"`:** each visitor's browser asks the GitHub API for the latest release. Anonymous requests are limited to 60 an hour per visitor, and results are cached for the browser session, so this is fine for a few dozen plugins. If the repo has no releases, the highest version tag is shown instead, and Download gets that tag's source code zip. For very large lists, write the version out by hand instead.

**Tip:** if the site shows nothing after an edit, `plugins.json` probably has a syntax error, usually a missing or extra comma. Paste it into https://jsonlint.com to find it.

## Community submissions

Visitors click **+ Submit a plugin**, which opens a GitHub issue form. From there:

1. **Automated checks** (`plugin-check.yml`) run as soon as the issue is opened or edited. They read the repository, its latest release jar and the source at that tag, without building or running anything, and post a report on the issue. The issue gets a `pending-review` or `checks-failed` label. The checks are described in [CONTRIBUTING.md](CONTRIBUTING.md).
2. **You review it.** Work through the report's ⚠️ items and the reviewer checklist in the comment. Each flagged pattern should be explained by what the plugin does. When in doubt, ask the submitter on the issue, or try the plugin on a test appliance.
3. **Approve or reject:**
   - Add the **`approved`** label to publish it. `plugin-publish.yml` checks that you have write access to this repo, re-downloads the release file and confirms its SHA-256 matches the file that was checked, then adds it to `plugins.json` and closes the issue. The entry is pinned to that exact file, so a later release can't slip onto the site unreviewed. If the submitter gave an icon, it's re-encoded as a fresh PNG in `icons/`.
   - Add the **`rejected`** label to close it. Add a comment saying why.
4. **Updates:** every Monday, `plugin-updates.yml` looks for new releases of pinned plugins and opens a **Plugin update** issue for each. It runs the same checks and includes a link to the code changes since the reviewed version. Approve it the same way. You can also run it any time from the **Actions** tab.

To re-run the checks on an issue, edit it, or run **Check plugin submission** from the Actions tab with the issue number.

Your own plugins with `"version": "auto"` aren't pinned and aren't checked for updates. They always offer their latest release.

**Setup:** nothing extra is needed. The labels are created on the first submission. If a workflow fails with a permissions error, go to **Settings → Actions → General → Workflow permissions** and make sure the workflows' own permission settings are allowed.

## Change the title and colors

- The title, subtitle and **Submit a plugin** link are at the top of `plugins.json` under `"site"`. Remove `submitUrl` to hide the button.
- The disclaimer wording is in `index.html` (search for "Disclaimer").
- The colors are the `--accent` variables at the top of `style.css`.

## Preview locally

Browsers won't load `plugins.json` from a file opened by double-clicking, so run a tiny local server from this folder:

```
python3 -m http.server 8000
```

Then open http://localhost:8000.
