# Building a strategy RPG with Patchling

In [The Bells of Saltmere](https://255bits.github.io/patchling-saltmere/), you equip four commanders and pick a formation. They fight on their own. When the screen fills with arrows and spells, it should still be easy to tell who attacked whom.

One motion pass changed how Odo’s fireball leaves his hand and how it lands. Use that edit to see how a game project can turn a design goal into a testable patch.

[Try the patch](https://255bits.github.io/patchling-saltmere/#patch){ .md-button .md-button--primary }
[Play the game](https://255bits.github.io/patchling-saltmere/play/){ .md-button }
[See the source](https://github.com/255BITS/patchling-saltmere){ .md-button }

## Replay an edit without a key

In the browser, choose **Apply patch**. The page runs Patchling for JavaScript on the original two files, verifies the results against the released source and unlocks the **After** view. Pause the clip and toggle between views. The two recordings use the same simulation ticks and differ only in the projectile renderer.

To apply the same saved diff with Patchling for Python, start in a new directory. The first command downloads the example. The next commands install the pinned CLI in a virtual environment and run the replay.

```bash
git clone --depth 1 https://github.com/255BITS/patchling-saltmere.git
cd patchling-saltmere
python3 -m venv .demo
. .demo/bin/activate
python -m pip install patchling==0.9.9
python tools/replay.py
```

The [replay script](https://github.com/255BITS/patchling-saltmere/blob/main/tools/replay.py) copies the two original files into a temporary directory. From there it invokes the equivalent of this command, with the absolute path of the saved proposal.

```bash
patchling-apply --local-only --smart-match --anchored-context --diagnostics /path/to/replay/motion.patch
```

All 14 hunks in [the proposal](https://github.com/255BITS/patchling-saltmere/blob/main/replay/motion.patch) should match. The script checks each output byte for byte against the released Odin file. With the [Linux toolchain installed](https://github.com/255BITS/patchling-saltmere#replay-the-real-edit), `python tools/replay.py --compile` also rebuilds the whole game and checks its WebAssembly digest.

## Why this edit needed a second pass

The initial proposal touched nine files. The local matcher placed 32 of 34 hunks. In `volley_art.odin` the surrounding text differed. In `flourish.odin` the lines marked for deletion differed. Guessing at either location could have changed the wrong effect.

The studio kept the successful edits in a candidate and supplied the diagnostics and updated source to the next Patchling request. That request produced the smaller two-file correction you just replayed. The first file now draws a moving core and trail. The second lets the upgraded costume follow the direction of travel.

For your own project, use [recovery checkpoints](../recovery.md) to distinguish an interrupted application from a request that needs fresh content. Replaying a saved proposal locally can avoid paying to generate it again.

## Put the CLI inside a build loop

Saltmere uses [bootstrap.sh](https://github.com/255BITS/patchling-saltmere/blob/main/bootstrap.sh) for setup and [run.sh](https://github.com/255BITS/patchling-saltmere/blob/main/run.sh) for one edition at a time. The driver chooses what to change and how to check it. Patchling generates and applies the diff.

| Step | What the example does | What to reuse |
| --- | --- | --- |
| Select inputs | Rank files locally and pass explicit paths, a brief and relevant game screenshots. | Give the model the code that owns the behavior and a way to see the issue. |
| Record the proposal | Use `--save-diff`, `--apply-json`, `--diagnostics` and `--recovery-dir`. | Keep the original proposal separate from the candidate files. Treat the checkpoint as private. |
| Apply | Try local matching with `--local-first` and `--anchored-context`. Use the author model for new edits and reserve the smaller model for unresolved merges. | Inspect unresolved hunks before deciding what to retry. |
| Test | Compile Odin to Wasm, simulate the game in Python and run the browser at two viewport sizes. | Check the thing the player sees. A successful patch alone only establishes that text matched. |
| Decide | Keep the last playable build until its replacement passes. The next brief includes measured outcomes and screenshots. | Bound corrections and stop on provider errors. |

For this campaign GPT-6.3 Astra authored the proposals. Luna was configured for merge assistance. The two editions used 29 generation requests with recorded usage and zero model merge requests. The optional artwork pipeline uses Nanoodle separately.

## Give the next pass evidence

Try **Shop → Linn → Oil Flask → Try before choosing** in the [released game](https://255bits.github.io/patchling-saltmere/play/). On the initial High Road and Open Line setup, the item changes the outcome even if you make no combat interventions and defer promotions. The shop can run both possibilities before you spend Gold.

Python trains ParticleGAN networks against the same Wasm simulation the player runs. The [model explorer](https://255bits.github.io/patchling-saltmere/play/networks/#teams) lets you switch off one army’s learned tactics, keep the same starts and compare the results. One useful follow-up for the next edition came from a separate layout test. At Twin Mills, the two roads produced 64 and 26 wins on 84 starts each. The planner can investigate the route, formation and timing behind that gap.

Run `./run.sh --dry-run` from the checkout to see the stage briefs offline. **Generating new editions spends provider credits.** Read the [setup and billing notes](https://github.com/255BITS/patchling-saltmere#build-your-own-campaign) first. For a smaller starting point, see [bounded automation](automation.md), [source filtering](advanced.md) and the [patchling-apply reference](../patchling-apply.md).
