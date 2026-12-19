---
title: Build a game that improves with each run
description: Watch a battle change, compare two endings and use two short Patchling scripts to turn the last playtest into the next edition.
guide_css: examples/saltmere-media/guide.css
preview_image: https://255bits.github.io/patchling-saltmere/images/share.jpg
preview_alt: The Bells of Saltmere and its four commanders at Bell Bridge
---

# Build a game that improves with each run

Give the model two briefs. **The first defines the game. The second defines how to improve it.** Keep both and feed each playtest into the next run. You can grow one campaign, branch a favorite version or generate a new world from the same template.

<figure class="saltmere-reel">
  <video controls playsinline muted preload="metadata" width="900" height="400" poster="../saltmere-media/fireball.webp" aria-label="Odo casts a fireball before and after the motion patch" aria-describedby="fireball-note">
    <source src="../saltmere-media/fireball.mp4" type="video/mp4">
    <source src="../saltmere-media/fireball.webm" type="video/webm">
    <a href="../saltmere-media/fireball.mp4">Download the silent comparison</a>
  </video>
  <figcaption id="fireball-note">Watch Odo’s hand in <em>The Bells of Saltmere</em>. The second shot adds a bright core and a trail you can follow to the target. Same battle, same timing. Only the projectile drawing changes.</figcaption>
</figure>

[Compare editions](#compare-two-endings-in-your-browser){ .md-button .md-button--primary }
[Play Saltmere](https://255bits.github.io/patchling-saltmere/play/){ .md-button }
[Try the scripts](#try-three-editions-without-a-key){ .md-button }

## How the loop works

Run `bootstrap.sh` once to turn your design rules into a first playable game. Run `run.sh` once per improvement. **The game changes. The scripts stay put.** Your next prompt gets the saved game and evidence of how it plays.

<picture class="saltmere-loop">
  <source media="(max-width: 660px)" srcset="../saltmere-media/loop-mobile.svg">
  <img src="../saltmere-media/loop.svg" alt="Bootstrap makes the first game. Each run chooses a goal from the report, asks Patchling to patch a copy and playtests it. Keep a passing game and feed its report into the next run. On failure, repair the copy or keep the previous game.">
</picture>

Two kinds of learning happen here. **The author model** gets instructions, files and fresh observations on each call. The project carries the memory between calls. GPT’s weights stay fixed. **The game’s own networks** train on simulated battles. Saltmere uses ParticleGAN to fit 40 small networks for tactics, terrain, projectile flight, camera framing and forecasts. [Switch off one army’s learned tactics](https://255bits.github.io/patchling-saltmere/play/networks/#teams) and compare the same starts.

## Compare two endings in your browser

Can you make **every formation worth choosing**? In this [four-turn practice game](https://github.com/255BITS/patchling-saltmere/tree/main/mini), 12 points wins a route. A formation earns a point for the design score when it wins at least one route alone. An army that dominates every route can only earn one point.

Select a version to replay all nine matchups. Select a number to see how the four turns add up. **Run 2** and **Sprint** start from the same save and try different goals. The scores come from the [four practice patches](https://github.com/255BITS/patchling-saltmere/tree/main/mini/examples). This preview computes them locally without contacting a model.

<div class="edition-lab" id="edition-lab" hidden>
  <div class="edition-picker" role="group" aria-label="Compare playtest results">
    <button type="button" aria-pressed="true">First game</button>
    <button type="button" aria-pressed="false">Run 1</button>
    <button type="button" aria-pressed="false">Run 2</button>
    <button type="button" aria-pressed="false">Sprint</button>
  </div>
  <div class="edition-result">
    <div class="edition-score"><span>Design score <strong id="edition-score"></strong></span><span>✓ Victory at 12</span></div>
    <table class="edition-grid" aria-label="Points per formation and route">
      <thead><tr><th scope="col">Formation</th><th scope="col">Bell Bridge</th><th scope="col">Twin Mills</th><th scope="col">Gull Abbey</th></tr></thead>
      <tbody></tbody>
    </table>
    <div aria-live="polite" aria-atomic="true">
      <div class="edition-maths"><strong id="match-title"></strong><span id="match-total"></span></div>
      <p id="edition-report"></p>
    </div>
    <a id="edition-diff" href="https://github.com/255BITS/patchling-saltmere/blob/main/mini/examples/start.patch">Read the patch</a>
  </div>
</div>
<script type="module" src="../saltmere-media/editions.js"></script>
<noscript><p>Use the short scripts below to run this comparison in your terminal. The two endings both score 3/3. The Outriders score 14 at Gull Abbey in one ending and 19 in the other.</p></noscript>

## Try three editions without a key

To apply the changes yourself, use [two short Bash scripts](https://github.com/255BITS/patchling-saltmere/tree/main/mini) and a [Python referee](https://github.com/255BITS/patchling-saltmere/blob/main/mini/lab.py). The scripts apply hand-written teaching patches with the real Patchling CLI. You need Bash, Git and Python 3.10 or later.

```bash
git clone --depth 1 https://github.com/255BITS/patchling-saltmere.git
cd patchling-saltmere
python3 -m venv .demo
. .demo/bin/activate
python -m pip install patchling==0.9.9
cd mini
./bootstrap.sh
python3 lab.py play
```

Pick **Twin Mills** and **Fire Arrows**. You need 12 points. The route checks range three times and speed once. You score `3 + 3 + 3 + 2 = 11`. Try the other formations. Nobody can win there.

```bash
./run.sh
python3 lab.py play
```

Pick the same pair. Fire Arrows spent one point of guard on range. You now score `4 + 4 + 4 + 2 = 14`. That win comes at a price. The archers can no longer hold Bell Bridge.

### Branch from the same save

At **2/3**, copy the game before running the last improvement. Give one copy a different instruction. You can do this without a key.

```bash
cp -R . ../sprint
./run.sh
(cd ../sprint && FINISH=sprint ./run.sh)
```

The normal finish gives Outriders **14 at Gull Abbey and 8 at Bell Bridge**. The [sprint finish](https://github.com/255BITS/patchling-saltmere/blob/main/mini/examples/sprint.patch) asks for the largest winning margin. The same riders score **19 and 4**. Both editions pass at 3/3. Do you prefer a flexible company or a dramatic gamble? Play both and use that answer to write the next brief.

## Write the two briefs

### 1. Teach the model what to invent

Separate the rules you want to keep from the choices the model gets to make. Here’s a shortened [mini/bootstrap.sh](https://github.com/255BITS/patchling-saltmere/blob/main/mini/bootstrap.sh). The full file also gives an example of the JSON format.

```bash
exec ./run.sh --init "$@" <<BRIEF
Design a four-turn tactics game about ${THEME:-holding a bridge at dawn}.
Invent three routes and three formations. Name them for the setting.
Give each formation eight points across guard, range and speed.
Each turn tests one trait. Twelve points wins.
Make a different formation worth taking on each route.
BRIEF
```

For Saltmere the [standing brief](https://github.com/255BITS/patchling-saltmere/blob/main/run.sh#L1390) fixes the player’s role. You equip commanders, choose a route and watch the battle unfold. The author invents a company, class paths and encounters. Compare those instructions with [the campaign blueprint they produced](https://github.com/255BITS/patchling-saltmere/blob/main/edition/blueprint.json).

### 2. Teach the model how to improve it

Give the author a goal, the latest failure and a boundary. Keep the test outside the files it can change. Here’s the core of [mini/run.sh](https://github.com/255BITS/patchling-saltmere/blob/main/mini/run.sh), shortened to show the live path. **This path calls a paid model.** The runnable script creates and cleans up the temporary copy and defaults to free practice patches.

```bash
#!/usr/bin/env bash
set -euo pipefail
if [[ $(python3 lab.py score) == 3 ]]; then exit 0; fi

# Include the actual scores in the next request.
goal="Change one formation. Keep its eight-point budget and all routes.
Increase the number of formations that win a route alone.
$(python3 lab.py report)"

# Work on a disposable copy of game.json.
work=$(mktemp -d .trial.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
cp game.json "$work/"
(
  cd "$work"
  patchling --openai --model gpt-6.3-astra --reasoning-effort xhigh \
    --call --save-diff change.patch "$goal" game.json
  patchling-apply --local-only --smart-match --anchored-context change.patch
)
python3 lab.py accept "$work/game.json"
```

Patchling writes a proposed diff. The local matcher tries to place it. The [referee](https://github.com/255BITS/patchling-saltmere/blob/main/mini/lab.py) then plays all nine matchups, checks the budget and rejects a change unless the score improves. A rejected candidate leaves the last game intact. A score of 3/3 stops the next run before a model call.

To generate your own variants, [use a new theme and `--live` in a clean copy](https://github.com/255BITS/patchling-saltmere/tree/main/mini#grow-a-different-game). For a new game, change the starting brief. To keep the cast and explore a different solution, copy the accepted game and change the improvement brief. Each live call can cost money even if the game fails its checks.

## See it in the full game

A Saltmere edition has room for several focused passes. The [bootstrap script](https://github.com/255BITS/patchling-saltmere/blob/main/bootstrap.sh#L5418) hands the first edition to the same driver used by later runs. Follow the work in [run.sh](https://github.com/255BITS/patchling-saltmere/blob/main/run.sh).

1. **Plan from evidence.** The [planner](https://github.com/255BITS/patchling-saltmere/blob/main/run.sh#L11081) reads the current party, screenshots and measurements. It names a player decision and predicts what should change on screen.
2. **Patch one concern at a time.** The [pass list](https://github.com/255BITS/patchling-saltmere/blob/main/run.sh#L11436) covers gameplay, review, interface, map, performance, motion, sound and legibility. The driver [selects files locally](https://github.com/255BITS/patchling-saltmere/blob/main/run.sh#L12324) and [calls Patchling](https://github.com/255BITS/patchling-saltmere/blob/main/run.sh#L12400) with the goal and relevant images. GPT-6.3 Astra writes new content. Luna is reserved for unresolved merges. The two published editions recorded 29 generation requests and zero model merges.
3. **Test what players get.** Compile Odin to WebAssembly. Python [trains and compares networks](https://github.com/255BITS/patchling-saltmere/blob/main/run.sh#L6786) against the same simulation the browser runs. [Browser tests](https://github.com/255BITS/patchling-saltmere/blob/main/run.sh#L12575) check desktop and phone layouts. The driver [publishes a passing build](https://github.com/255BITS/patchling-saltmere/blob/main/run.sh#L13228) with its weights and records [feedback for the next round](https://github.com/255BITS/patchling-saltmere/blob/main/run.sh#L14021).

For example, at Twin Mills the two roads produced [64 wins and 26 wins in 84 starts each](https://github.com/255BITS/patchling-saltmere/blob/main/docs/networks.md). That gap gives the next edition a question. Is the harder road unfair, or can’t players see the danger? One branch could change cover. Another could keep the map and preview the enemy’s first volley. Replay identical starts, then watch a new player choose. Those are two experiments you can try.

### Replay an edit without a key

The fireball at the top of this page took a second pass. Patchling placed 32 of 34 hunks in a nine-file proposal. Two sections had stale context or deletion lines. The driver kept the successful edits in a candidate and sent back the mismatches with the updated files. The [correction](https://github.com/255BITS/patchling-saltmere/blob/main/replay/motion.patch) matched all 14 hunks across two files.

[Apply it in your browser](https://255bits.github.io/patchling-saltmere/#patch) or run the [Python replay](https://github.com/255BITS/patchling-saltmere/blob/main/tools/replay.py) from the repository root with the virtual environment active.

```bash
python tools/replay.py
```

Both replays compare the resulting files byte for byte with the release. The [comparison footage](https://github.com/255BITS/patchling-saltmere/blob/main/NOTICE.md#recordings) isolates the renderer in one file so you can see exactly what it changed. Learn how to [recover an interrupted proposal](../recovery.md) without generating it all over again.

## Run your own campaign

Start with `./run.sh --dry-run` at the **repository root** to inspect the prompts for free. The [full setup and billing notes](https://github.com/255BITS/patchling-saltmere#build-your-own-campaign) cover Linux tools, private keys and optional Nanoodle artwork. **Here, both scripts use paid generation by default.** Set a provider budget before running them. A single edition can make several calls. Run the batch only after bootstrap succeeds.

```bash
# Paid. Create one campaign and try at most three improvements.
if ./bootstrap.sh; then
  for edition in 1 2 3; do
    ./run.sh || break
  done
fi
```

Play your favorite edition. Save a copy before trying a new direction. To roll a new cast and world from the same template, `./bootstrap.sh --fresh` archives the current campaign and starts a new paid one. The [walkthrough](https://github.com/255BITS/patchling-saltmere/blob/main/docs/loop.md) shows where to change the prompts, checks and pass order.
