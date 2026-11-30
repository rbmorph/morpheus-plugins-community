// Loads plugins.json and renders the cards. You shouldn't need to edit this file
// to add plugins: just edit plugins.json.

const state = { items: [], query: "" };

const grid = document.getElementById("grid");
const empty = document.getElementById("empty");
const search = document.getElementById("search");
const template = document.getElementById("card-template");

// Parse "https://github.com/owner/repo" -> { owner, repo }
function parseGithub(url) {
  const m = /github\.com\/([^/]+)\/([^/#?]+)/.exec(url || "");
  return m ? { owner: m[1], repo: m[2].replace(/\.git$/, "") } : null;
}

// If "version" is "auto", show the latest GitHub release. If the repo has no
// releases, fall back to its highest version tag. Results are cached for the
// browser session to stay well under GitHub's anonymous rate limit.
function compareVersions(a, b) {
  const parts = v => v.replace(/^v/i, "").split(/[.-]/).map(x => (isNaN(x) ? x : Number(x)));
  const pa = parts(a), pb = parts(b);
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    const x = pa[i] ?? 0, y = pb[i] ?? 0;
    if (x === y) continue;
    if (typeof x === "number" && typeof y === "number") return x - y;
    return String(x).localeCompare(String(y));
  }
  return 0;
}

async function latestRelease(gh) {
  const key = `release-v2:${gh.owner}/${gh.repo}`;
  try {
    const cached = sessionStorage.getItem(key);
    if (cached) return JSON.parse(cached);
  } catch (_) {}

  const api = `https://api.github.com/repos/${gh.owner}/${gh.repo}`;
  let info = null;
  try {
    const res = await fetch(`${api}/releases/latest`);
    if (res.ok) {
      const data = await res.json();
      const assets = data.assets || [];
      const asset = assets.find(a => /\.zip$/i.test(a.name)) || assets.find(a => /\.jar$/i.test(a.name)) || assets[0];
      info = {
        version: data.tag_name,
        url: data.html_url,
        file: asset ? asset.browser_download_url : null,
        fileName: asset ? asset.name : null,
        source: `https://github.com/${gh.owner}/${gh.repo}/archive/refs/tags/${data.tag_name}.zip`
      };
    } else {
      const tagsRes = await fetch(`${api}/tags?per_page=100`);
      if (tagsRes.ok) {
        const tags = (await tagsRes.json()).map(t => t.name).filter(n => /^v?\d/.test(n));
        if (tags.length) {
          const top = tags.sort(compareVersions).pop();
          info = {
            version: top,
            url: `https://github.com/${gh.owner}/${gh.repo}/releases`,
            file: null,
            source: `https://github.com/${gh.owner}/${gh.repo}/archive/refs/tags/${top}.zip`
          };
        }
      }
    }
  } catch (_) {}

  if (info) {
    try { sessionStorage.setItem(key, JSON.stringify(info)); } catch (_) {}
  }
  return info;
}

function render() {
  const q = state.query.trim().toLowerCase();
  const visible = state.items.filter(item => {
    if (!q) return true;
    const haystack = [item.name, item.description, ...(item.tags || [])].join(" ").toLowerCase();
    return haystack.includes(q);
  });

  grid.replaceChildren();
  empty.hidden = visible.length > 0;

  for (const item of visible) {
    const card = template.content.firstElementChild.cloneNode(true);
    const gh = parseGithub(item.github);

    // The title links to the GitHub project.
    const title = card.querySelector(".name a");
    title.textContent = item.name;
    if (item.github) { title.href = item.github; title.title = "View on GitHub"; }
    card.querySelector(".desc").textContent = item.description || "";

    // Icon: use the one given, otherwise fall back to the GitHub owner's avatar.
    const img = card.querySelector(".logo img");
    img.src = item.icon || (gh ? `https://github.com/${gh.owner}.png?size=128` : "");
    img.alt = `${item.name} logo`;
    img.onerror = () => { img.remove(); };

    const tags = card.querySelector(".tags");
    for (const t of item.tags || []) {
      const li = document.createElement("li");
      li.textContent = t;
      li.title = `Filter by "${t}"`;
      li.addEventListener("click", () => { search.value = t; state.query = t; render(); });
      tags.appendChild(li);
    }

    // Repo button.
    const repo = card.querySelector(".repo");
    if (item.github) repo.href = item.github; else repo.remove();

    // Download button: downloads the latest release's file directly.
    //   - default: the release's .zip file, or its .jar if there's no .zip
    //   - "download": "source"  -> the release's source code zip
    //   - "download": "<url>"   -> that exact URL
    const dl = card.querySelector(".download");
    const ver = card.querySelector(".version");
    const fixedUrl = /^https?:/i.test(item.download || "") ? item.download : null;
    dl.href = fixedUrl || (item.github ? `${item.github.replace(/\/$/, "")}/releases/latest` : "#");
    ver.textContent = item.version && item.version !== "auto" ? item.version : "";
    if (item.reviewed) {
      ver.title = `Reviewed ${item.reviewed}` + (item.sha256 ? `\nSHA-256: ${item.sha256}` : "");
    }

    if (gh && (!fixedUrl || item.version === "auto")) {
      if (item.version === "auto") ver.textContent = "…";
      latestRelease(gh).then(info => {
        if (item.version === "auto") ver.textContent = info ? info.version : "";
        if (!info || fixedUrl) return;
        const useSource = item.download === "source" || !info.file;
        dl.href = useSource ? info.source : info.file;
        dl.title = useSource ? `Download source code (${info.version}.zip)` : `Download ${info.fileName}`;
      });
    }

    grid.appendChild(card);
  }
}

search.addEventListener("input", e => { state.query = e.target.value; render(); });

fetch("plugins.json", { cache: "no-cache" })
  .then(r => r.json())
  .then(data => {
    if (data.site?.title) {
      document.title = data.site.title;
      document.getElementById("site-title").textContent = data.site.title;
    }
    document.getElementById("site-subtitle").textContent = data.site?.subtitle || "";
    const submit = document.getElementById("submit-link");
    if (data.site?.submitUrl) { submit.href = data.site.submitUrl; submit.hidden = false; }
    state.items = (data.items || []).sort((a, b) => a.name.localeCompare(b.name));
    render();
  })
  .catch(err => {
    grid.textContent = "Couldn't load plugins.json. If you opened index.html straight from disk, run a local server instead (see README).";
    console.error(err);
  });
