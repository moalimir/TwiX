# Operator voice samples

Add at least three distinct replies or posts that you wrote. Use one Markdown
blockquote per sample, with a blank line between samples. Prefix every line of a
multiline sample with `>`. The drafter uses the first five examples. When there
are three or four, it can fill the remaining slots from published top performers.

<!-- Original default example for a discussion of inference benchmarks. -->

> I'd run the same prompts twice, once with an empty cache and once with a shared prefix. How much of the speedup survives the cold run?

<!-- TEMPORARY stand-ins, written to unblock drafting. Dry/technical Sharp Peer
     style, modeled loosely on @giffmana / @karpathy. Not copied from anyone's
     posts. Replace with the operator's chosen reference account or own writing. -->

> 4-bit quant looks free until long-context retrieval. The accuracy cliff shows up past ~32k, not on the short-prompt benchmarks everyone screenshots.

> Long context doesn't kill RAG, it moves the cost. Re-reading 1M tokens per query is a pricing decision dressed up as an architecture change.

> The bottleneck is almost never the model. It's tail latency when one shared executor saturates under load.
