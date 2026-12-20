# Pixel Slinger

Local web console for image and video generation across seven providers - **Kling AI**
(`api-singapore.klingai.com`), **BytePlus ModelArk** (`ark.ap-southeast.bytepluses.com`),
**fal.ai** (`queue.fal.run`), **QwenCloud** (`dashscope-intl.aliyuncs.com`), **Google Gemini**
(`generativelanguage.googleapis.com`), **Bria** (`engine.prod.bria-api.com`) and **bfl.ai**
(`api.bfl.ai`). Drag-and-drop file input, every request and response streamed to an on-page
terminal, results saved to disk the moment they land.

Each provider keeps its own key and its own transport; the proxy picks between them by hostname,
so one provider's body can never go out signed with another's key. A host that belongs to no
provider is refused outright rather than proxied.

| Provider | Host | Auth | Flow |
|---|---|---|---|
| Kling AI | `api-singapore.klingai.com` | `Authorization: Bearer KLINGAI_API_KEY` | POST `/<capability>/<model>`, GET `/tasks?task_ids=` |
| BytePlus | `ark.ap-southeast.bytepluses.com` | `Authorization: Bearer BYTEPLUS_API_KEY` | video: POST `/contents/generations/tasks`, GET `.../{id}`; image: POST `/images/generations`, synchronous |
| fal.ai | `queue.fal.run` | `Authorization: Key FAL_KEY` | POST endpoint id, GET `status_url` then GET `response_url` |
| QwenCloud | `dashscope-intl.aliyuncs.com` | `Authorization: Bearer QWENCLOUD_API_KEY` | video: POST `/api/v1/services/aigc/video-generation/video-synthesis` (`X-DashScope-Async: enable`), GET `/api/v1/tasks/{id}`; image: POST `/api/v1/services/aigc/multimodal-generation/generation`, synchronous |
| Google Gemini | `generativelanguage.googleapis.com` | `x-goog-api-key: GEMINI_API_KEY` | images: POST `/models/{id}:generateContent`, synchronous; Omni video: POST `/interactions`, then poll the Files API |
| Bria | `engine.prod.bria-api.com` | `api_token: BRIA_API_KEY` | v2: POST `/v2/image/edit/<route>`, GET `status_url`; v1 vehicle routes synchronous |
| bfl.ai | `api.bfl.ai` | `x-key: BFL_API_KEY` | POST `/v1/<model>`, GET `polling_url` |

Three providers sign with `Bearer`, so the hostname is the only thing keeping the BytePlus,
Kling and QwenCloud keys apart. `is_ark` / `is_kling` / `is_qwen` compare the parsed hostname
exactly - a lookalike host matches none of them.

## One form layout, one naming scheme

Every model page lays its fields out in the same order:

1. Mode / task selector (where the model has one)
2. Prompt, then the prompt variables (image models, excluding expand/outpaint models), then a negative prompt (where supported)
3. Inputs: Source image / First frame, Last frame, Reference images, Reference videos, Reference audio, masks
4. Aspect ratio / size, Resolution, Duration, Number of images
5. Model-specific knobs (camera, steps, guidance, placement...)
6. Output format, then Seed, then app-side toggles (Outlier guard)

The same input carries the same label on every page (a still to edit is **Source image**, a
video's opening and closing stills are **First frame** / **Last frame**, extra stills are
**Reference images**). Forms expose media controls only. These are pinned in each model's
`shape()` and have no control anywhere:

| Pinned | Value | Where |
|---|---|---|
| Watermark | off | BytePlus, Kling, Qwen-Image, Wan |
| Generated audio | off | BytePlus Seedance, Kling, fal Seedance / Kling 2.6, Wan |
| Multi-shot | off | Kling 3.0, Kling 3.0 Omni |
| LLM prompt rewrite | off | Qwen-Image (`prompt_extend`), FLUX 3 Edit (`enable_prompt_expansion`), bfl (`prompt_upsampling`) |
| Safety | provider default | fal checkers on; FLUX 3 Edit tolerance 4; bfl tolerance 2 |
| Gemini response | image only, 1 candidate, no thought images | every Nano Banana model |

Saved files are named `<input>_<code>.<ext>` after the first input image (single or
multi-image field alike), or `<code>_<folder>.<ext>` when there is no input image. Codes are
family + version + variant; a model reached through fal.ai as well as its own API gets `-fal`:

| Image | Code | Video | Code |
|---|---|---|---|
| Nano Banana 2.1 / 2 Lite / Pro / 2.5 | `nb21` `nb2l` `nbp` `nb25` | Kling 3.0 / motion control | `k30` `k30mc` |
| Qwen-Image 3.0 Pro / 2.1 Pro / 2.1 Turbo | `qi30p` `qi21p` `qi21t` | Kling 3.0 Omni / O1 | `k30o` `ko1` |
| Seedream 5.5 / 5.0 pro (BytePlus) | `sd55p` `sd5p` | Kling 2.6 / motion control / 2.5 Turbo | `k26` `k26mc` `k25t` |
| Seedream 5 Pro Edit (fal) | `sd5pe` | Kling 2.6 Pro / 2.5 Turbo (fal) | `k26-fal` `k25t-fal` |
| FLUX 3 Edit / FLUX 2 Pro Outpaint (fal) | `fx3e` `fx2po` | Seedance 2.5 / 2.0 / 2.0 fast / 2.0 mini (BytePlus) | `se25` `se20` `se20f` `se20m` |
| Bria FIBO Expand 1.5 (fal) | `fibo15x` | Seedance 1.5 Pro (fal) | `sd15` |
| FLUX.1 Kontext pro / Expand pro (bfl) | `fx1kp` `fx1xp` | Wan3.0 / Prime / HappyWan Prime | `wan30` `wan30p` `hwanp` |
| Bria Relight / Enhance / Increase Resolution / Vehicle Reflections / Harmonize | `brlt` `benh` `bures` `bvrfl` `bvhrm` | Gemini Omni Flash 1.2 / 1.1 | `omni12` `omni11` |

`node test_naming.js` checks every reachable code is unique and that multi-image models are
named after their input.

## Google Gemini Images

Under **Image Editors → Google Gemini Images**, choose Nano Banana 2.1,
Nano Banana 2 Lite, Nano Banana Pro,
or the original Nano Banana (Gemini 2.5 Flash Image; restricted legacy access).
Uses `GEMINI_API_KEY` and the `models/:generateContent` proxy/auth path.

Upload a source image plus optional references and describe the edit. A prompt
without images generates a new image. Output uses the existing preview, automatic
save, and image post-generation scripts. Inline results are first stored locally;
thought images are not saved as final images. No provider credentials enter the UI.

Every Nano Banana model has the same form: prompt, prompt variables, source image, reference
images, aspect ratio (default 9:16), resolution (default 2K where offered) and seed. Requests ask
for an image-only response with one candidate and thoughts off (the 2.5 model has no thinking
config, so that part is left out there).

### Prompt variables

Use optional placeholders in the prompt template:

```text
Set the scene in the {{location}} during the {{time_of_day}},
wearing {{wardrobe}}, with a subtle {{expression}} expression. Preserve the person's identity.
```

Choose **Time of day**, **Location**, **Subtle face expression** and **Wardrobe** from the dropdowns.
**Random** draws a value each time you queue a request; the console shows which. Automatic retries
of that request keep the same value. Edit the available values on the **Configuration** tab.
Help under the Prompt label lists the placeholders; the template stays editable. New/Update save the
original placeholders along with the selections, so Load restores both. Every selector starts on
**Random** unless the model has a default prompt, in which case that prompt's saved selections
apply. Choices survive switching tabs during the session; Clear inputs resets them. Only placeholders actually
used in the template require a selection before queueing. Prompts without placeholders
work as before. The resolved text, not the placeholders or dropdown fields, is sent to the provider.
Available on every non-expand image model that takes a prompt (Nano Banana, Qwen-Image, Seedream,
FLUX 3 Edit, FLUX.1 Kontext). Image expand/outpaint models (FIBO Expand, FLUX 2 Pro Outpaint,
FLUX.1 Expand, and any expand/outpaint models added in the future) deliberately omit the Prompt
variables section. Check with `node test_prompt_variables.js`.

Limits: 14 image inputs, 20 MB total inline request; original Nano Banana works
best with up to 3 references. Lite is 1K only.
There is no separate negative-prompt parameter.

Verified against Google's [model catalogue](https://ai.google.dev/gemini-api/docs/models),
[REST image guide](https://ai.google.dev/gemini-api/docs/generate-content/image-generation),
and [REST schema](https://ai.google.dev/api/generate-content) on 2026-10-28.
Offline tests: `node test_gemini_images.js`.

## Start / stop

**First run:** install with `PixelSlinger-Setup.exe` (see [Install](#install-windows-installer)), or run `setup.bat` once (see [Setup (by hand)](#setup-by-hand)).

**Start:** double-click `start.bat`. It first pulls the latest `main` from GitHub (fast-forward
only - a copy without git, or with a local edit in the way, just starts as it is), then a console
window opens, the tunnel comes up after a few seconds, and the browser opens on
http://127.0.0.1:8787. Python 3.10+, no pip install.

**Stop:** press `Ctrl+C` in that console window - the tunnel is torn down on the way out and it
prints `tunnel closed`. If you closed the window, lost it, or the server is running detached,
double-click `stop.bat` instead.

`stop.bat` reads `.server.pid` (written at startup) and kills exactly those two processes - the
server and its own tunnel - so it can never touch an unrelated tunnel of yours.

Closing the console window with the X does **not** stop the tunnel: Windows leaves the child
process running and it keeps serving `uploads/` to the internet. Use Ctrl+C or `stop.bat`. To
check nothing is left over:

```powershell
Get-Process cloudflared -EA SilentlyContinue     # should return nothing
```

## Install (Windows installer)

**You need at least one API key** from one of the 7 providers (Kling AI, BytePlus ModelArk,
fal.ai, QwenCloud, Google Gemini, Bria, bfl.ai) before you start - the installer will not finish
without one. One key that covers images and one that covers videos is recommended.

1. Download `PixelSlinger-Setup.exe` from the [Releases page](https://github.com/dedkamaroz/pixel-slinger/releases).
2. Run it. It is not code-signed, so Windows SmartScreen may say "Windows protected your PC":
   click **More info**, then **Run anyway**.
3. Enter your key(s) on the **API keys** page and click through to **Install**.

It installs for your user only (no admin) into `%LOCALAPPDATA%\PixelSlinger` and downloads, each
pinned to a version and checked against its SHA-256: a private Python (official embeddable build,
in `.python\`), a private Git (`.mingit\`, only if Git is not installed already), cloudflared, and
the app itself from GitHub - so it updates itself on every start like a cloned copy. Start Menu
entries: **Pixel Slinger**, **Pixel Slinger - API keys** (opens `.env` in Notepad - restart the app
after saving), **Stop Pixel Slinger** and **Uninstall**. Running the installer again repairs or
updates an install and keeps your keys. Uninstalling asks whether to delete your results, saved
prompts, settings and keys; it keeps them unless you say yes.

## Setup (by hand)

**The short version:** download the repo (green **Code** button on GitHub -> **Download ZIP**, then
right-click the zip -> Extract All; or `git clone` if you have git - a cloned copy updates itself
every time `start.bat` runs, a zip never does), double-click **`setup.bat`**, then double-click
**`start.bat`**. `setup.bat` installs Python if it is missing, downloads
`cloudflared` next to the other files, and opens `.env` in Notepad for your keys. It is safe to run
again any time - it skips whatever is already done.

You still have to bring your own API keys; there is nothing to sign into in the app itself.

The long version, if you would rather do it by hand:

1. Put your keys in `.env`:
   ```
   KLINGAI_API_KEY=api-key-kling-...
   QWENCLOUD_API_KEY=sk-ws-...
   BYTEPLUS_API_KEY=your_byteplus_key_here
   FAL_KEY=your_fal_key_here
   GEMINI_API_KEY=...
   BRIA_API_KEY=...
   BFL_API_KEY=...
   ```
   Keys stay server-side. The browser never sees them and they are redacted in the console log.
   The header carries a badge per provider; any of them can be missing and the tabs belonging to
   the others still work. A call to a provider whose key is absent is refused before it leaves
   the machine rather than being sent with the wrong credential.

2. Make your dropped files reachable by the providers' servers. By default the server starts a
   free **cloudflared quick tunnel** (random hostname, no account, no login). `setup.bat` drops
   `cloudflared.exe` in this folder; alternatives:
   ```
   scoop install cloudflared          # no admin needed
   winget install --id Cloudflare.cloudflared
   ```
   Optionally, set `TUNNEL_SSH_HOST` in `.env` to route instead via a reverse SSH tunnel to your
   own VPS (which serves the files over HTTPS at a fixed hostname) - useful if Cloudflare blocks
   the tunnel edge from your network, as it does from some VPN egress IPs. That setting lives in
   the gitignored `.env`, so it only affects the machine that sets it; everyone else keeps using
   cloudflared.

   The TUNNEL badge in the header goes green and the log prints the public base once connected.
   Without a working tunnel, uploads still work locally but no provider can reach the URL, and
   every job fails on their side - fal with a download error, Kling with `Something went wrong
   when we tried to get the contents of the file`, BytePlus with a fetch failure.

## The tunnel

By default the server opens a `cloudflared` quick tunnel at startup; its hostname is random and
**changes every restart** - the proxy rewrites the input URLs per request. Set `TUNNEL_SSH_HOST`
in `.env` to instead hold a reverse SSH tunnel to your own VPS at a fixed `https://<host>`,
reconnecting automatically if it drops; because that lives in the gitignored `.env`, the choice
is per-machine. Either way, if the tunnel drops the badge goes red; restart with `start.bat`.

## Why a tunnel is needed

Every provider here takes image and video inputs as **public URLs**, not as uploads. A dropped
file has to be served somewhere their workers can reach it, which is all the tunnel does:
`uploads/` on this machine, reachable from outside for as long as the server runs.

It is not equally removable per provider, and only the blockers below are verified here:

- **BytePlus refuses inline uploads for reference videos** outright (confirmed 20/08/2026).
- fal is polled rather than webhooked and is believed to accept its own storage URLs and data
  URIs, which would make it tunnel-free - **not tested from here**.
- Kling's media parts are documented as a `url`. Its fetcher reports "not valid base64" on a
  malformed URL, which suggests the field is dual-mode, but that is inference, not a test.

So the tunnel stays. Removing it would mean a second upload path per provider and would still
leave BytePlus reference videos dead.

## What is exposed, and for how long

The tunnel is a reverse proxy, not storage. Files only ever live in `uploads/` on this machine.

- **While the server runs:** anything in `uploads/` is fetchable by anyone holding the URL, with
  no auth. Quick-tunnel hostnames are unguessable but not secret.
- **After you stop it:** the tunnel dies and the URLs stop resolving. Cloudflare does not retain
  a copy - `/files/` responses come back `CF-Cache-Status: DYNAMIC`, served from origin, never
  edge-cached, and sent `Cache-Control: no-store, private`.
- **Stopping the server deletes nothing.** Originals stay in `uploads/` until you remove them:
  `Remove-Item uploads\*`.
- **The provider keeps its own copy.** Each worker fetches the file, and results sit on their
  CDNs. Nothing here can reach that. For KYC-sensitive source material that is the retention
  that actually matters: assume anything submitted is out of your control.

## Tabs

The nav is two guarded-switch groups plus standalone Gallery and Configuration switches. Lift a guard to see the
models inside; picking one latches that switch and loads its form.

**Image Editors**

| Tab | Provider | Endpoint |
|---|---|---|
| QwenCloud Qwen-Image | QwenCloud | publisher page: `qwen-image-3.0-pro` on `/multimodal-generation/generation` - text to image, or edit with 1-3 reference images, 1-6 outputs, synchronous |
| Google Gemini Images | Google | publisher page: Nano Banana 2.1, 2 Lite, Pro, 2.5 on `/models/{id}:generateContent` |
| Bytedance | BytePlus | publisher page: Dola-Seedream-5.5 and 5.0-pro on `/images/generations` - up to 10 reference images, synchronous |
| fal.ai | fal.ai | publisher page: FLUX 3 Edit (`blackforestlabs/flux-3/edit-image`, opens here, up to 10 reference images), Bria FIBO Expand 1.5 (`bria/fibo-edit-1.5/expand`, outpaint onto a larger canvas), Seedream 5 Pro Edit (`bytedance/seedream/v5/pro/edit`, up to 10 reference images, 1-6 outputs), FLUX 2 Pro Outpaint |
| bria.ai | Bria | publisher page: Relight, Enhance, Increase Resolution, Vehicle Reflections, Vehicle Harmonize |
| bfl.ai | bfl.ai | publisher page: FLUX.1 Kontext [pro], FLUX.1 Expand [pro] |

**Video Generators** - five publisher pages, each with its own model drop-down.

| Page | Models |
|---|---|
| QwenCloud Wan-Video | `wan3.0-video`, `wan3.0-video-prime` (same inputs, faster, double the price) - text, first/last frame, or up to 10 image / 5 video / 5 audio references plus a document or web link, 2-30s or smart duration, 480P-1080P |
| Google (Omni) | `gemini-omni-1.2-flash`, `gemini-omni-1.1-flash` |
| Kling AI | Kling 3.0 (+ motion control), 3.0 Omni, O1, 2.6 (+ motion control), 2.5 Turbo |
| BytePlus Seedance | `dreamina-seedance-2-5-260628` (480p/720p, to 30s, 30 image / 10 video / 10 audio refs), `dreamina-seedance-2-0-260128` (to 4k, 4-15s), `-2-0-fast-`, `-2-0-mini-` |
| fal.ai | `fal-ai/kling-video/v2.5-turbo/pro/image-to-video` (opens here), `fal-ai/bytedance/seedance/v1.5/pro/image-to-video`, `fal-ai/kling-video/v2.6/pro/image-to-video` |

**Gallery** - the post-gen console and this session's request history.

**Configuration** - the prompt-variable values, post-gen chain output retention (separately for
videos and images), and the post-gen scripts, up to eight per category. All of these are stored in
`config.json` next to `server.py`, which is gitignored. The first run creates it
and moves any `POSTVIDGEN_n` / `POSTIMGGEN_n` lines out of `.env`; the removed lines are kept in
`config_backups/`. The tab works only on the computer running the server, not through the tunnel.

### Publisher pages

Models that share a publisher share a page: one nav entry, a brand plate at the top, and a
drop-down that swaps between that publisher's models. Kling 2.6 appears twice on purpose - once
on Kling's own API and once on fal - because pages group by who bills you, and having both a
click apart is what makes them comparable.

First visit opens the publisher's newest model (`models[0]`; the lists are ordered newest first).
After that it opens whatever was used last, remembered in `localStorage` under
`pubModel:<page id>`. A remembered id that no longer exists falls back to the newest.

**Switching models keeps your inputs.** `FORMS`, `OUTS` and `STATUS` are keyed by service id, so
each model keeps its own form state, result cards and live status line whether you leave it by
picking another model or by leaving the page. A job queued on 2.5 Turbo keeps polling and saving
while you set up a shot on 3.0 Omni.

Adding a model is one entry in the service map plus one line in `PUBLISHERS.<page>.models`.
Adding a publisher is one `PUBLISHERS` entry, one nav line and three CSS custom properties.

### Prompt library

Every tab with a prompt box has its own saved-prompt store: a picker above the box listing titles
newest-first, plus **New** / **Update** / **Load** / **Delete** / **Default**. Opening a tab loads
that model's default prompt (marked "(default)" in the list; the **Default** button turns green when the
selected prompt is it, and clicking it again clears it), or the most recent prompt if none is set.
A live character count sits under the field's label - spaces included, titles excluded.

**Settings travel with the prompt.** New and Update save every setting on the tab with the text:
mode, aspect ratio, resolution, duration, seed, prompt variables and the rest - everything except
the input images and other uploaded media. Load replaces whatever is on the form with the saved
settings, including ones set by hand; settings the record does not hold go back to their defaults.
Opening a tab applies the settings of the model's default prompt only; with no default, the form
opens on its own defaults. A prompt saved before this existed has no settings and leaves the form
alone on Load: load it, set the values, and click **Update** to store them with it.

Prompts, default prompts and post-gen profiles live in `user_config.json` next to `server.py`,
keyed by model id. The file is gitignored and is created on the first save. Each change is sent
as one keyed operation, so two open tabs cannot overwrite each other, and the previous file is
kept as `user_config.json.bak`. If the file will not parse, the server refuses to read or write
it until it is fixed or moved aside, rather than overwriting it.

**Moving from browser storage.** Earlier versions kept prompts in the browser's `localStorage`.
The first page load after updating (which `start.bat` opens) moves them automatically. The server
first writes the raw browser data to `config_backups/browser-prompts-<origin>-<time>.json`, backs
up any existing `user_config.json`, merges without dropping anything, then re-reads the file and
checks that every prompt arrived. A prompt whose id is already taken by a different prompt is kept
as a "(browser copy)". Only after that check passes does the page mark the move as done. The
browser copy is never deleted, and a failure is reported and retried on the next load. Each browser
and address (127.0.0.1, localhost, the tunnel) migrates its own prompts the first time it opens
the page.

The library is attached by `renderService` to any field literally named `prompt`, so a new tab
inherits the picker, buttons and counter from its ordinary field spec. `test_prompt_store.js`
pins that hook.

For modes with a video input, the prompt bar also offers an optional **Saved reference
video** dropdown. Put numeric-named videos (`1.mp4`, `2.mov`, etc.) in `video_reference/`;
they are listed in numeric order. Select the input role too on models with both feature
and base videos. **New** / **Update** saves the selected filename and video workflow with
the prompt; **Load** (including automatic loading on first open) restores them. Select
**No saved reference video** and **Update** to remove the association. Old prompts still work.
The original stays in `video_reference/`; queuing stages a copy through the existing
`uploads/` and tunnel flow (200 MB maximum; provider-specific limits still apply).
Keep the file in place: a missing file stops queuing with an error. Restart the server
and reload the page after installing this update; reopen the model to refresh the file list.

### Saving results

Files land in `uploads/`. Results **save themselves the moment a job finishes** - no clicking -
into the folder in the Save-to box, or `outputs/` if that box is empty or unusable.

**Source folder.** A dropped file's real path is invisible to a web page, so "save next to the
import" works the other way round: the **Source folder** button opens a native folder picker once
per session, and results then write straight into that folder. The bytes come through
`GET /api/blob?url=` (provider CDNs send no CORS headers, and the endpoint answers the local page
only, never the tunnel). Chrome/Edge only, and the pick does not survive a refresh.

Filenames are `<model>_<destination folder>.<ext>`: with the box set to `C:\new\dir` a Seedance
render lands as `C:\new\dir\sd2_dir.mp4`, then `sd2_dir_2.mp4` - a previous render is never
overwritten. The folder half comes from where the file *actually* landed, so a rejected path is
named `sd2_outputs.mp4` rather than claiming a folder it never reached. The extension comes from
the result URL, or from the CDN's `Content-Type` when a signed URL carries no extension.

A fal job returning several images saves each one: `sd5e_dir.jpeg`, `sd5e_dir_2.jpeg`, and so on.
The card's button re-saves on demand and reads `Retry save` if the fetch failed - result URLs sit
on a CDN and do expire, which is why the save no longer waits for a click.

### Post-generation scripts

Saved output can be put through local scripts, up to three per file in an order you choose.
**Videos** and **images** have separate lists that never mix. Set them on the **Configuration**
tab, up to eight scripts each.

In a model's post-gen row the slot number **is** the run order. A blank slot runs nothing, and three
is the ceiling per file however many are defined. Only the row that applies to the open tab is shown,
and a hidden row runs nothing. Each row has a **chain** box, off by default: off, every picked script
runs on the original saved file; on, each script is handed what the one before it wrote. The
drop-down label is the command's own filename, and saved changes apply without a restart.

Each command runs with **its own folder as the working directory**, so a relative venv activates,
and with `stdin` at DEVNULL so a trailing `pause` gets EOF rather than waiting on a keypress. The
saved file's path is appended as the last argument, or substituted for `{}` if the command names
a spot for it. Scripts run strictly in sequence and each is handed **what the previous one
produced** - the newest file of the same kind that appeared beside its input, or the same file if
it wrote none. A failure stops the chain rather than feeding on a half-written file.

On the **Configuration** tab, **Post-gen chain output** has separate settings for **Video chains**
and **Image chains** (`Save every step` by default, or `Keep last step only`). When set to `Keep
last step only`, once a chained run finishes without error, the original saved file and any
intermediate step files are removed so only the last step's output remains. If a step fails
mid-chain, earlier files are left intact.

Which scripts run is the local page's decision: a request arriving over the tunnel runs none, the
same rule that governs the save folder.

#### Post-gen profiles

Each model version can have one profile. Open the model, set the row's slots and **chain** box,
and click **Set Post-Gen Profile**. The button is amber while the model has no profile and green
once it has one; clicking it again replaces the profile. A model with a profile loads it into the
row whenever it opens, and editing the row there only changes a draft until you click Set. Models
without a profile use the global picks as before. A job runs the picks shown when it was queued,
even if you have switched to another model by the time it saves.

#### Optional face-likeness gate

Add `D:\Tools\LVFace\compare_faces.bat` as an image script on the **Configuration** tab.
Select **compare_faces** in the local page's image post-gen row. It runs first regardless of its selected
slot, from its own directory, with two paths: the first source/reference image and the generated
image. Videos and text-only generations skip this check.

Every output in an image batch must pass before any is shown, kept, or handed to the other
selected scripts. On `unlikely same person`, the whole attempt is discarded and the original
request is retried, up to **five generations total**. A pinned seed advances on each retry.
The console reports exhaustion; a script error or missing verdict stops immediately rather
than spending more generation requests. Retries are new provider requests and may be billed.

#### AI detector loop (Resemble.ai + Hivedetect)

Next to the image post-gen row's **chain** box there is an **AI check loop** box (image
generators only). Ticked, every generated image is scored by both **Resemble.ai** (image
score) and **Hivedetect** (AI-generated and deepfake heads), and only an image at or below
all three thresholds reaches the save folder:

- Each generation - with the face-likeness gate running first, as above - is staged under
  `outputs/.ai-loop/`, never in the save folder. Nothing is written there until the loop
  finishes.
- With **chain** ticked, the scripts form a true chain - each one runs on what the one
  before it wrote, even when that output failed the detectors (cumulative cleanup, e.g. a
  renoise pass applied after an upscale), and the first passing output cancels the scripts
  after it. A script that exits non-zero stops the chain, as it does outside the loop. With
  **chain** unticked, every script processes the generated image itself, all of them run,
  and the best passer is kept.
- If nothing passed, the generation is resubmitted (a pinned seed advances), up to **five
  generations**. If none of them pass, the closest image - the one with the most margin
  under the thresholds - is kept, with a console warning; its staging folder stays alive
  across the retries for exactly that. Every other candidate is deleted with its staging
  folder.
- Thresholds and the repo folder live on the **Configuration** tab under **AI detector
  loop**, one per score, 0-1, default 0.5. They are read at click time; a run in flight
  keeps its own.
- **AI detector repo folder** names this machine's ai-gen_detection checkout (for
  example `D:\Tools\ai-gen_detection`); its `.env` holds `RESEMBLE_API_KEY` and
  `THEHIVE_SEC_API_KEY` (or numbered `THEHIVE_SEC_API_KEY_1`, `_2`, ... keys), and they
  never reach the browser. When Hive returns a rate/daily-limit response (such as HTTP 429
  / "too many requests"), the server marks that key exhausted for the UTC day in
  `cache/thehive-keys.json` (shared with `ai-gen_detection`) and automatically rotates to
  the next available key. Left blank,
  the whole feature hides: no loop checkbox, no thresholds. A folder that is typed in
  but wrong - it does not exist, has no `.env`, or the keys are missing - is reported in
  the console and **stops the task** before any provider request is spent.
- Every check is one line in both consoles, naming the image and the producing script by
  filename only: `AI check gen_001.png [renoise.bat]: Resemble 0.208 (AUTHENTIC),
  Hive AI-gen 0.34, deepfake 0.01 - pass`.
- Each checked image costs one Resemble.ai detection and one Hivedetect request (Hive
  allows 100 requests a day). A full five-generation loop with three scripts can spend
  around twenty of each.
- With the post-gen frame folded, a green **AI loop on** chip in the summary line shows
  the loop is armed; muted **AI loop off** when it is not.

### Workflows (two-step model chains)

A workflow chains two saved prompts across models: **Image -> Video**, **Image -> Image**, or
**Video -> Video**. Set them up at the bottom of the **Configuration** tab: **Add workflow**, give
it a name, pick the **Flow**, choose Step 1's model and saved prompt, then Step 2's model and saved
prompt, and **Save workflows**. A step keeps its own copy of the prompt: the text, the negative
prompt, the settings and any saved reference video. Each save copies the prompt afresh from the
model's library, so edits made there are picked up. A prompt that is no longer in the library
(deleted, or saved on another machine) shows as **(saved copy)** and is kept as it is.

On Step 1's model tab, a **Workflow** drop-down appears under the form. Picking a workflow loads
Step 1's prompt and settings, the same as **Load** in the prompt bar. Tick the workflow checkbox
and queue the request as usual. When each Step 1 result is saved, it is uploaded again under its
saved name and Step 2 runs on it using Step 2's prompt and settings, placing Step 1's output into
the first matching image or video input that mode offers (preferring `base_video` for video edits).
For example, Wan reference-to-video takes an image as Image 1 beside the saved reference video, and
frame-to-video takes it as the first frame. Step 2 saves with Step 2's own post-gen profile, or the
global picks for that category if it has none, and its status and result appear on Step 2's tab.

For **same-category workflows** (**Image -> Image** and **Video -> Video**), post-gen scripts
(including `compare_faces`) are skipped on Step 1 and run only on Step 2's output. Cross-category
**Image -> Video** workflows keep running image post-gen scripts on Step 1 and video post-gen
scripts on Step 2. If Step 2's saved mode has no matching input (e.g. text-to-video), the console
reports the error.

Workflows live in `workflows.json`, which git tracks. Commit and push it to share workflows, and
the installer and `start.bat`'s update bring them to every install. A copy whose `workflows.json`
was edited locally keeps its edits, but `git pull` cannot update the file there until those edits
are committed or reverted. Reference videos are not in git, so a workflow that names one needs the
same file in that machine's `video_reference/`.

### Running several jobs at once

Each provider's key badge in the header shows its jobs: **orange** pulse while a generation runs,
**red** for an error you have not seen yet, and **blue** pulse once a generation has finished
and been saved but its post-gen scripts are still running. A chained run counts as one, so the
blue stays on until the last script in the chain exits (or the chain stops on a failure), and
until every saved file's run has finished. The face-likeness gate runs before the result is
accepted, so it shows as orange. The server marks the end of each run with a `pgEnd` event and
also lists the runs still going in `/api/config`, so a missed event clears within 5 seconds.

Jobs are independent - the server is threaded, each tab polls on its own, and results save as
they land. Queue one model, switch tabs, queue another, and both finish. State is keyed by model
rather than by what is on screen, so that holds for models behind a publisher page's drop-down as
well as for whole tabs. The Save folder box and the script drop-downs are global and read at save
time, so every result of a session lands in the same folder under the same chain.

## Kling AI

Kling's own open platform, six image-to-video models behind one page.

**Host.** `https://api-singapore.klingai.com`. `api.klingai.com` answers too, but task ids are
regional: a job created on one host is invisible from the other. This key was issued in
Singapore.

**Auth.** `Authorization: Bearer KLINGAI_API_KEY`. Most write-ups describe a JWT signed from an
AccessKey/SecretKey pair with a ~30 minute expiry - that is the older scheme. The key this
account holds is a static `api-key-kling-...` string the platform accepts as a plain bearer
token: no signing, no key pair, nothing to refresh.

**One request shape, one poller.** Every model is POST `/<capability>/<model-id>` with typed
parts in `contents`, knobs in `settings`, id/watermark in `options`. (2.1 Master, the last model
on the legacy flat `/v1/videos/image2video` route, was dropped on 02/09/2026 ahead of Kling
delisting it.)

The reply is `{code, message, request_id, data:{...}}` and the task id is *nested* at `data.id`.
The top-level `request_id` names the HTTP call, not the job. Polling is
`GET /tasks?task_ids=<id>`, answering
`data: [{id, status, outputs: [{type, id, url, duration}], message, billing: [{amount}]}]` with
`status` in `submitted / processing / succeeded / failed`.

### Silent and unwatermarked, on every model

No Kling tab offers an audio or a watermark control. `klingShape` pins `settings.audio: "off"`
and `options.watermark_info.enabled: false` on every model.

Both platform defaults go the other way - a generated soundtrack on the models that have one, and
a watermarked copy - so **both have to be sent, not merely omitted**. `test_kling.js` asserts
that no tab has grown either control back and that neither value reaches the wire any other way.

2.6's Voices field went with them. Voices only ever speak over a native soundtrack, so with
audio pinned off the field could not do anything - it is gone from the form, from `klingShape`
and from the wire, and the tests keep it that way.

### The five tabs

| Tab | Endpoint | Notes |
|---|---|---|
| Kling 3.0 | `/image-to-video/kling-3.0` | first + optional last frame, up to 3 elements, 720p/1080p/4k, 3-15s |
| Kling 3.0 (motion control) | `/motion-control/kling-3.0` | mode on the same tab - appearance image + motion video, 1 element, character orientation |
| Kling 3.0 Omni | `/omni-video/kling-3.0-omni` | adds reference images, a feature video and base-video editing; aspect ratio |
| Kling O1 | `/omni-video/kling-o1` | same input set, 720p/1080p, 3-10s |
| Kling 2.6 | `/image-to-video/kling-2.6` | first + optional last frame, 720p/1080p, 5s/10s |
| Kling 2.6 (motion control) | `/motion-control/kling-2.6` | as 3.0's, without elements |
| Kling 2.5 Turbo | `/image-to-video/kling-2.5-turbo` | first + optional last frame, 720p/1080p, 5s/10s |

**House defaults.** 10s on every i2v tab (12s on 3.0) and 720p. Multi-shot is pinned off on 3.0
and 3.0 Omni, the two models that take it, and there is no control for it. 2.6 and
2.5 Turbo only take a last frame at 1080p, so on both tabs the resolution select narrows to 1080p
the moment a last frame lands and reopens when it is cleared - the form never offers the 720p the
validator refuses. fal's Kling endpoints have no resolution field, so their tabs only say so.

Kling 3.0 Turbo (`/image-to-video/kling-3.0-turbo`) exists and is not wired up. Adding it is one
entry in `klingVideos` plus one line in `PUBLISHERS.pubKling.models`.

**Motion control as a mode.** It is a second endpoint on the same model rather than a model of
its own, so on the 3.0 and 2.6 tabs it is a `Mode` drop-down that swaps the path out from under
the form. `svc.kling` is therefore a function of form state, not a constant, and the output
abbreviation changes with it (`k30` / `k30mc`) so the two never overwrite each other on disk.

**Elements** are managed by their own CRUD API (`/v1/general/advanced-custom-elements`) and are
not wired into the console. The forms take the ids it returns, as JSON, in Kling's own shape:
`[{"element_id":"123","id":"Zhang"}]`. The `id` half is the name `@Zhang` in the prompt resolves
to. Custom voices (`/v1/general/custom-voices`) are not used at all now that audio is off.

**Reference numbering.** On the omni tabs the prompt addresses inputs as `@image_1`, `@video_1`.
Those names come from the `id` on each content part, which `klingShape` assigns in form order.

### Verified against the live API on 21/08/2026

Run with the account's own key, not read off the docs.

- **A real render.** `/image-to-video/kling-2.5-turbo`, 720p, 5s, one first frame: `succeeded`
  after ~50s, one `.mp4`, `billing.amount` 1.5 units. That is what fixed the response shape - the
  docs carry no response body for the task query.
- **Every route reachable.** All seven paths answer with a field-level validation error rather
  than a 404.
- **Unknown fields are ignored, not refused.** `{"zzz_nope": 1}` returns 200 on every model, so a
  box the API silently drops would read as set on the form while doing nothing: acceptance is not
  evidence of support.
- **Duration is an int in `settings`** and a select hands back a string, so `klingShape` casts it
  once rather than trusting five field specs to agree.

**Where the field lists came from.** `app.klingai.com/global/dev` is a Vue SPA that returns HTTP
446 to anything that is not a browser. Each doc page is a lazily-imported JS module listed in
`assets/api-module-loader-*.js`; importing one under node yields the reference as structured data.
That is the source for the tables, with the live validator as the tie-breaker.

## BytePlus ModelArk

The account sits in **ap-southeast-1**, and ModelArk is regional: `ark.ap-southeast.bytepluses.com`
is the only host that answers for it. The region is the host - not a path segment, header or body
field.

One platform, two flows, model id in the body rather than the path:

```
video   POST /api/v3/contents/generations/tasks   -> {"id": "cgt-..."}
        GET  /api/v3/contents/generations/tasks/{id}
             -> {"status": "queued|running|succeeded|failed|cancelled|expired",
                 "content": {"video_url": "...", "last_frame_url": "..."}}
image   POST /api/v3/images/generations           -> {"data": [{"url": "..."}]}   (synchronous)
```

Video bodies carry scalars at the top level (`resolution`, `ratio`, `duration`, `seed`,
`return_last_frame`, plus `generate_audio` and `watermark`, both pinned `false`) and media in a `content` array of typed parts,
each tagged with the job it does:

```json
{"model": "dreamina-seedance-2-0-260128",
 "content": [{"type": "text", "text": "..."},
             {"type": "image_url", "image_url": {"url": "..."}, "role": "first_frame"},
             {"type": "image_url", "image_url": {"url": "..."}, "role": "reference_image"},
             {"type": "video_url", "video_url": {"url": "..."}}],
 "resolution": "720p", "ratio": "16:9", "duration": 8, "generate_audio": false, "watermark": false}
```

`arkShape()` does that conversion from the flat form fields; `test_byteplus.js` pins the output.

Verified on 20/08/2026 by sending deliberately invalid requests - nothing generated, nothing
billed. ModelArk resolves the model first and validates fields in a fixed order, so an
out-of-range `duration` guarantees the request dies before generation while the error message
reports on everything else.

- All model ids resolve; a made-up one answers `404 InvalidEndpointOrModel.NotFound`.
- **Unknown body fields are ignored, not rejected** - a typo fails silently and the model uses its
  default. Every field the tabs send was confirmed recognised.
- **The task type is inferred from the content roles**: text alone is `t2v`, a `first_frame` is
  `i2v`, first + last is `flf2v`, a `reference_image` is `r2v`.
- Roles are how the platform tells a reference from a frame: `first_frame`, `last_frame`,
  `reference_image`, `reference_video`, `reference_audio`. An unknown role is a hard 400.
- A `last_frame` alone is refused; `reference_audio` cannot be the only reference on the 2.0
  series (2.5 does support audio-only).
- Seedance 1.5 Pro is no longer offered on ModelArk; it stays on the fal.ai page
  (`fal-ai/bytedance/seedance/v1.5/pro/image-to-video`, output code `sd15`) with the camera fixed
  and audio off.
- Seedream's pixel ceiling is **4,624,220**, quoted by the validator. `watermark` has no control
  on the Dola form; it is pinned `false` in `shape()`, because the platform default is on.

Notes that cost time if you meet them cold:

- **Every reference needs an explicit job in the prompt** (`[Image 1] is the woman...`), and shots
  split with time codes (`[0-4s]: ... [4-8s]: ...`). An unaddressed reference is silently ignored,
  and negative phrasing does not work - say what should be there.
- **Reference videos must be URLs.** The API will not take an inline upload, so the tunnel must be
  up for them.
- **Seedream 5.0 Pro takes about two minutes per image** and answers on the same request, which is
  why the proxy's outbound timeout is 240s. It supports neither `stream` nor
  `sequential_image_generation` - either is a 400 - so neither is offered.
- **Seedance 2.5 needs a prepaid resource pack**, not just balance. Without one the call returns
  `ModelNotOpen` rather than a validation error.
- ModelArk blocks real human portraits as references. Expect face-heavy sources to be rejected at
  submit.
- Model ids carry a release date and are what the API keys on, so each tab shows its id in the
  form heading. If BytePlus rotates one, `arkVideos` / `sd5pro` is the single place to change it.

## QwenCloud

[qwencloud.com](https://www.qwencloud.com) is the international storefront for Alibaba's Model
Studio. Its `sk-ws-...` keys answer on the DashScope-native routes of
`https://dashscope-intl.aliyuncs.com/api/v1` - the workspace-scoped
`{id}.<region>.maas.aliyuncs.com` hosts in Alibaba's own docs belong to keys cut in the Model
Studio console, not to a QwenCloud one.

**Auth.** `Authorization: Bearer QWENCLOUD_API_KEY`. Two pages, one per output kind, so each
sits in the nav group whose post-gen script row it needs:

| Page | Model | Flow |
|---|---|---|
| QwenCloud Qwen-Image (Image Editors) | `qwen-image-3.0-pro` | POST `/services/aigc/multimodal-generation/generation`, synchronous - the image URLs come back in the same response under `output.choices[].message.content[].image` |
| QwenCloud Wan-Video (Video Generators) | `wan3.0-video`, `wan3.0-video-prime` | POST `/services/aigc/video-generation/video-synthesis` with `X-DashScope-Async: enable` -> `output.task_id`, then GET `/tasks/{id}` until `task_status` is terminal; `output.video_url` |

Both post the same envelope: `model` at the top, inputs under `input`, every knob under
`parameters`. `qwenShape` in the page does the split; `test_qwen.js` checks it.

**Qwen-Image-3.0-Pro.** The prompt goes as `input.messages[0].content[0].text` (up to 4,500
tokens) and reference images as `{image: url}` parts after it, addressed as `Image 1`, `Image 2`,
`Image 3` in the prompt - any image switches the model from text-to-image into edit. `size` is free-form `width*height` between 512x512 and 2048x2048 of
area, billed in two tiers (1k / 2k), so the chips offer one size per tier per shape. The LLM
prompt rewrite (`prompt_extend`, on by default at the API) and the watermark are pinned off, so
thinking and rewrite mode never apply. 2.1 Pro and Turbo share the form with up to 10
references and no negative prompt. `negative_prompt` (3.0 only) is in their API
reference but their model guide lists Qwen-Image as ignoring it - the box stays, as a request.

**Wan3.0-Video.** Either a prompt or at least one media input. Media is a typed list -
`first_frame`, `last_frame`, `reference_image` (10), `reference_video` (5), `reference_audio`
(5), `file` (1), `link` (1). Their two hard rules are that the frame types and the reference
types cannot share a request, and that a document and a link cannot either. The form enforces
the first with a mode select - text-to-video, frame-to-video, reference-to-video - that gates
which inputs are offered, the way Kling's image-to-video / motion-control switch does; for the
second the document wins and the link is dropped. Editing or extending a clip is
reference-to-video with the clip as `Video 1` and the intent ("edit", "replace", "extend",
"continue") in the prompt. The prompt addresses references as `Image 1`, `Video 1`, `Audio 1`,
each type numbered on its own in the order the media list carries them, which is the order the
form shows them.

Their guide's recommendations are the form's defaults: `ratio` is `adaptive` whenever there is
an input to adapt to and a fixed ratio for text alone (adaptive is not offered there);
`duration` is 2-30, or -1 for smart duration, which their guide recommends for edits and
extensions because those keep the clip's own length; a value already typed survives a mode
switch, so the -1 is the hint's advice rather than something the form imposes. With a reference video, input plus output must
stay under 30s. No mode needs a minimum resolution and last frame does not force anything -
unlike Kling 2.5 / 2.6, where first-plus-last frame runs at 1080p only. `audio` defaults on at
no extra cost, `watermark` off. `wan3.0-video-prime` is the same model on the same route with
the same inputs, faster and at twice the per-second price; the drop-down is where the two are
told apart and the form is shared. Result URLs expire after 24 hours - the page saves on sight.

Fields, enums and limits were read off QwenCloud's own API reference on 02/09/2026 and
cross-checked against the Alibaba Model Studio page for each model. Neither has been run
against the live validator yet - the first real job is the check.

## fal.ai

Field lists were taken from fal's own OpenAPI document rather than the model page, so they are the
complete input schema and not a subset:

```
https://fal.ai/api/openapi/queue/openapi.json?endpoint_id=<endpoint id>
```

**Transport.** fal is a queue. Submit is a POST to `https://queue.fal.run/<endpoint id>`; the
reply carries `request_id`, `status_url` and `response_url`. The console polls `status_url` every
4s and fetches `response_url` once status is `COMPLETED`. It uses the URLs fal hands back rather
than building them - for a nested endpoint id like `bytedance/seedream/v5/pro/edit` the request
path is *not* the endpoint id, so constructing it by hand gets a 404.

**Seedream 5 Pro Edit** - `image_urls` (required, up to 10; past 10 only the last 10 count),
`prompt` (required), `image_size`, `num_images` (1-6), `output_format` (the safety checker stays at fal's default, on).
`image_size` is a union: an enum arm or an object `{width, height}`. The form drops the enum arm
and offers the same 12 chips as the Dola tab so the two can be run against each other on one size.
There is **no `seed`** on this endpoint - genuinely absent from the schema, re-confirmed against
fal's live OpenAPI on 20/08/2026 - and unknown fields are dropped rather than rejected, so
inventing one would read as a matched seed in an A/B that was never matched.

**Bria Expand** - `image_url` and `canvas_size` required, plus `original_image_size`,
`original_image_location`, `aspect_ratio`, `prompt`, `negative_prompt`, `seed`. Bria takes three
`[x, y]` pairs; the form asks for the six numbers separately and packs them at send time. A pair
is only sent when both halves are filled, because half a pair serialises as `[1200, null]` and
draws a shape error instead of the plain "field required" you want. Keep the subject above 15% of
canvas area. `aspect_ratio`, when set, overrides the placement fields.

The placement fields fill themselves as the source lands. Its long side is measured against the
canvas side of the same orientation: over 3/4 of it and the canvas becomes 4k in the source's
orientation (2160x3840 portrait, 3840x2160 landscape), otherwise the canvas stays as set. Either
way the source is scaled so its long side is half the matching canvas side - about a quarter of
the area - and centred. Square counts as portrait. The fields stay editable afterwards.

**Kling 2.5 Turbo i2v** - `image_url` and `prompt` required, plus `tail_image_url`, `duration`
(`"5"`/`"10"`, string), `negative_prompt`, `cfg_scale` (0-1). Nothing else is in the schema: no
resolution, aspect ratio, audio, voices or seed. **Kling 2.6 Pro i2v** adds `generate_audio` and
`voice_ids` and has no `cfg_scale`. Both tabs default to 10s and silent.

`sync_mode` is deliberately not exposed: it returns the image as a data URI and keeps the job out
of request history, which breaks save-to-disk.

Blank number fields stay blank all the way to the wire. `Number("")` is `0`, and on Bria's seed
and placement pairs `0` is a real value that means something else, so an empty box is dropped from
the payload rather than sent as zero. `test_fal_fields.js` pins that.

## Self-checks

All offline unless noted:

```
python test_server.py          python test_save_naming.py     python test_postprocess.py
node   test_kling.js           node   test_byteplus.js        node   test_fal_fields.js
node   test_naming.js          node   test_prompt_store.js    node   test_qwen.js
node   test_gemini_images.js   node   test_gemini_video.js    node   test_prompt_variables.js
node   test_job_status.js      python test_user_config.py     python test_config.py
node   test_workflows.js       python test_ai_loop.py
node   test_ai_loop_client.js
```
