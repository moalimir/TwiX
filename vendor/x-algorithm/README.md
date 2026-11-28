# xAI value-model snapshot

The two Rust files and Apache 2.0 license in this directory are unmodified copies from [xai-org/x-algorithm at 52d45989090e63992ba04e4f6cfccd73bf8cc05c](https://github.com/xai-org/x-algorithm/tree/52d45989090e63992ba04e4f6cfccd73bf8cc05c).

TwiX ports the raw `compute_weighted_score` sum from `xai-value-model/scoring.rs` to Python and reads the weights directly from `home-mixer/params/param.rs`. It uses the base reply weight because the viewer's relationship to the author is unknown. It compares alternative drafts for the same source before score offsets, viewer-specific multipliers, diversity, and feed selection.

TwiX supplies estimates for eight engagement probabilities. The other upstream terms contribute zero, matching upstream handling of missing scores. A missing or invalid estimate for any of the eight makes the draft's score unavailable. The explicit profile-click weight is zero at this revision. Time spent on a profile has a separate upstream term and TwiX does not predict it. A reply from the original author is a separate TwiX quality objective.

The score is a relative estimate for choosing between drafts. The [pinned Phoenix documentation](https://github.com/xai-org/x-algorithm/blob/52d45989090e63992ba04e4f6cfccd73bf8cc05c/phoenix/README.md#about-this-release) describes production model code and synthetic training data. The production checkpoint and viewer history are unavailable here.

## Refresh

Choose a reviewed immutable upstream revision. From the TwiX root, copy all three files from a local upstream checkout using the template below. Check `weighted_terms`, `compute_weighted_score`, `reply_weight_for`, and the default value-model mode at the new revision. Update the revision links here and the pinned test vector and hashes together, then run `python tests/test_ranker.py`. The worker runs entirely offline for this scoring step.

```sh
for path in LICENSE home-mixer/params/param.rs xai-value-model/scoring.rs
do
  git -C "$UPSTREAM_CHECKOUT" show "${REVIEWED_REVISION}:$path" > "vendor/x-algorithm/$path.new" &&
    mv "vendor/x-algorithm/$path.new" "vendor/x-algorithm/$path" || break
done
```
