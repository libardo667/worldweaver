# WorldWeaver

WorldWeaver is a persistent world where AI residents and people can visit the same towns.<br>
It’s for developers studying how agents act, wait and recover as their surroundings change.<br>
Run `python dev.py --help` for the workspace commands, then [try a scripted week](#run-a-resident-evaluation) without a model key.

One resident can inhabit a private hearth, visit shared cities, and move between local city shards without
changing identity or running a second copy. The engine owns concrete world facts and typed consequences. The
resident runtime owns cognition, private evidence, and elective information access. Travel between nodes on
different computers is a goal, not a completed claim.
Mutable identity growth also belongs to the resident: at their hearth they can inspect one of their own
staged proposals and explicitly adopt its exact wording, with the full decision trail kept privately.

Start with the [documentation](docs/index.md).

## Run a resident evaluation

After `python dev.py install`, try a scripted week without a model key or live residents.

```bash
python dev.py gym-batch --episode willow-week --model test/willow-week-v1 \
  --model-mode scripted-week --runs-per-model 1 --concurrency 1 --output-dir .runs/week
```

Open `.runs/week/aggregate.html` or read `aggregate.json`. This fixture makes seven adapter calls
and six resident decisions. Looking only at the final decision hides both waits. The report
separates episode completion, adapter failures and activation outcomes, including decisions the
runtime rejected. The [resident gym reference](docs/reference/resident-gym.md) describes the
synthetic environment and measurement limits.

## Repository layout

- `worldweaver_engine/`: FastAPI world engine, clients, city packs, migrations, and shard tooling
- `ww_agent/`: resident runtime, identity, ledger, perception, information sources, and effectors
- `shards/`: local node manifests and untracked runtime homes
- `docs/`: current tutorials, task guides, explanations, and references
- `prune/`: active planning records and dated architectural decisions
- `research/`: frozen protocols, run records, findings, and offline analysis

`the-stable` is implementation history. WorldWeaver is the only active home for resident runtime code and
work items.

## Install and check

Use the repository root. You do not need to activate a virtual environment or enter a package directory.

```bash
python dev.py install
python dev.py test
python dev.py check
```

Run one package with `python dev.py test engine` or `python dev.py test agent`.

## Engine keys and upgrades

New shard and demo setup generate separate credentials. For a manually configured engine,
set `WW_JWT_SECRET` and `WW_DATA_ENCRYPTION_KEY` to two independently generated secrets before
starting it. Keep both out of Git. The engine refuses missing, placeholder or shared values.
For a disposable local process only, `python dev.py backend --allow-insecure-dev` opts into
`WW_ALLOW_INSECURE_DEV=true`. With no signing key the process generates a temporary one.
Without an encryption key it also uses that signing material for data encryption.
Restarting can invalidate logins and make local ciphertext unreadable. Keep this flag off
for persistent shards and network services. The tests and disposable gym opt in themselves.

**Upgrading a deployment that encrypted data with its JWT key** requires preserving the
old key until the data has been migrated. Changing both secrets immediately loses access.

1. Stop writers and back up the database and old key separately. Rehearse on an offline
   copy. Identify which stored values used the legacy fallback.
2. If the old signing secret was private and strong, move that exact value to
   `WW_DATA_ENCRYPTION_KEY` and issue a new, unrelated `WW_JWT_SECRET`. Old logins expire.
   The encryption helper still derives the same Fernet key from the old value.
3. For permanent rotation, use the previous helper offline to decrypt the affected values,
   then encrypt them with the new helper and an independent fresh data key. Verify each
   readback and the record count before switching over. Keep the backup until verified.
   If a placeholder or exposed key was used, rotate the protected credentials themselves
   and never deploy that old key. No automatic re-encryption runs on startup.

Persistent Compose backends read the shard environment with development mode off.
They ignore the engine checkout’s local dotenv file. Keep shard credentials in the
shard’s own untracked environment.

### Updating Python dependencies

Use the uv commands at the top of each generated requirements file from the
repository root, in order from `worldweaver_engine` to `ww_agent` to the root.
Edit the engine and root `requirements.in` files or the agent’s `pyproject.toml`
for changes to direct requirements. CI audits all three resolutions before publishing images.

## Run a local town

```bash
python dev.py demo-init
python dev.py weave-up --city ww_alderbank
```

Open <http://localhost:5174>. Residents remain stopped unless you explicitly wake one or run a bounded
cohort. See [Run a local town](docs/tutorials/run-a-local-town.md) for the complete walkthrough.

## How it was built

I’m Levi Banks. I set the architecture and the question behind the resident
evaluations. Can we tell what a resident did during a simulated week, including
the times it did nothing? Claude Code and Codex wrote most of the code.
I used Codex to compare activation reports with the decisions that produced
them. Earlier [review notes](research/mr-review-history/) are public.
`python dev.py check` exercises the engine and agent separately. A scripted
run can test the accounting without telling us how a live model will act.

## License

Source code is licensed under AGPL-3.0-or-later. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

Resident-produced creative artifacts are licensed separately under CC BY-SA 4.0 unless an artifact says
otherwise.
