---
name: design-pass
description: |
  Performance work when small trims have run out and the target needs a new design.
  Picks where a redesign can pay, turns what must not change into a differential
  test, and drops a weak idea before it is built.
allowed-tools: |
  bash: rg, grep, cat, head, ls, git
  file: read
---

# Design pass

<purpose>
When trim after trim brings less, the next gain needs a different design. Large
rewrites usually fail on a wrong estimate or on one rare case, so both are checked
before the build.
</purpose>

## Steps

1. **Fix the unit of gain.** Name the one number the goal is measured in and how
   each benchmark adds to it. Work out the gap to the target in that unit. A design
   must be able to close a real part of the gap (say a third); less is a trim.
2. **Read earlier results first.** Profiles, shares per benchmark, the list of
   ideas already tried and why they lost. Profile only what is missing or older
   than the current code.
3. **Repair fast-but-rejected work first.** A change that measured fast and was
   turned down for another reason (one failing test, a review objection, no machine
   to time it) is the cheapest gain there is. Fix the stated fault and answer the
   objection with a number.
4. **Check your model against the best known result.** If someone already does
   better than your ceiling, your picture of the benchmark is wrong: start-up, input
   size, instruction set, what it really runs. Fix that before designing.
5. **Pick by ceiling.** For each benchmark the ceiling is 1 / (1 - share), where
   share is the part of the run you can remove. Skip harness and start-up cost,
   benchmarks where your code is a minority, and cost spread thin over many
   functions. Take the two with the most to gain.
6. **Ask the rebuild question, per benchmark.** "Started over today, what must this
   still produce?" Outputs, order, errors, limits, accounting. Then look for the
   shape that does only that: a direct path for the common case with the old code
   kept for the rest, or sharing and indexing in place of copying and rescanning.
7. **Turn the must-keep list into a differential test, before building.** Compare
   the new code with the old one, including the rare classes (odd machines, limits,
   error text, counts). Send rare inputs to the old code.
8. **Run a cheap kill test.** Prototype the riskiest part on one benchmark, measured
   the way that benchmark is bound (cycles for memory, instruction counts
   otherwise). Under half the promised gain: drop it and write down the miss.
9. **Build in stages.** Each stage passes the tests and is measured before the next.

## NEVER

- Design before reading what was already tried
- Trust an estimate that the best known result already beats
- Build the whole design before the riskiest part has been measured
- Change outputs, limits or error text to win speed

## ALWAYS

- Report the measured gain, the machine it was measured on, and what was not tested
