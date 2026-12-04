# Reasoning repetition recovery — patch for review

This branch only hosts a text patch for discussion on [NousResearch/hermes-agent#153142](https://github.com/NousResearch/hermes-agent/pull/153142). It is not a PR branch or a release.

The patch keeps the repetition guard. On supported local Chat Completions routes it makes at most one same-route, lower-effort request per turn, from the original verified read-only tool results. That request is answer-only: it cannot dispatch tools. Unverified checkpoints, already-started answers, and loss of turn authority stop recovery.

Download `0001-reasoning-repetition-recovery.patch.txt`. In a disposable checkout of upstream `1fb9176bb651a80ff13e74a1ff6943db2350b70c`, run:

```sh
git apply --check --index /path/to/0001-reasoning-repetition-recovery.patch.txt
git am /path/to/0001-reasoning-repetition-recovery.patch.txt
bash scripts/run_tests.sh tests/agent/test_reasoning_repetition_recovery.py -q
python scripts/check --commit HEAD
```

Use the developer and test environment from upstream `CONTRIBUTING.md`. On macOS/Python 3.14.9, the targeted run at the source revision passed 137 tests with 4 skips (including all 17 new cases); the source checker passed 23 checks. The loopback SSE fixture checks that a guarded request recovers over HTTP using the same recorded results, without a second tool dispatch. The patch preserves the reviewed source diff byte-for-byte; its mail header uses the submitting GitHub account’s no-reply address.
