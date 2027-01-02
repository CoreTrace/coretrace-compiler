# What a faster LLVM can give the analyzer: Amdahl's law, measured

[coretrace-stack-analyzer](https://github.com/CoreTrace/coretrace-stack-analyzer) first compiles its
input with LLVM and Clang, through compilerlib (the *load*), then analyzes it with its own code (the
*rest*). A faster LLVM only shortens the load. This document says how much that can give, checks the
answer against three builds of LLVM 20.1.8, and keeps the data to compute it all again.

| Name | The build of LLVM 20.1.8 |
| --- | --- |
| **apt** | the packages of apt.llvm.org |
| **R2** | the same sources and the same recipe, compiled with a profile (PGO) |
| **R4** | R2, whose two shared libraries BOLT then reordered |

**In short**

- The load takes 41 % of a run with apt. R2 makes it 1.22 times faster, R4 1.35 times.
- The law predicts a run 7.5 % shorter with R2 and 10.5 % with R4. We observed 7.7 % and 10.9 %.
- **No LLVM, however fast, can make this run more than 1.69 times faster than with apt**, nor bring
  it under about 88 seconds on the machine measured.
- From R2, what is left to gain is mostly in the analyzer: its cross-file summaries alone take more
  time than the whole load.

![Time of one run with each build, by phase: only the load becomes shorter](amdahl-law-time.svg)

## The law

Take a program that runs for 100 seconds, 40 of which are spent in one part. Make this part twice as
fast: it takes 20 seconds, and the program 80. The part is 2 times faster, the program only 1.25
times. Make the part infinitely fast: the other 60 seconds are still there, and the program is never
more than 1.67 times faster.

Gene Amdahl wrote this argument in 1967 about parallel computers[^1]. It holds for any improvement of
one part of a program:

$$S = \frac{1}{(1 - p) + \dfrac{p}{s}}$$

| Symbol | Meaning | Here |
| --- | --- | --- |
| $p$ | share of the time, *before* the change, spent in the part that changes; between 0 and 1 | share of the load |
| $s$ | how many times faster this part becomes | time of the load before / after |
| $1 - p$ | share of everything else, which does not change | share of the rest |
| $S$ | how many times faster the whole becomes | time of the run before / after |

The denominator is the new time, as a fraction of the old one: what did not change, plus what the
changed part still takes. When $s$ grows without limit, $p / s$ vanishes, and what is left is the
ceiling:

$$S_{\max} = \frac{1}{1 - p}$$

### Less time, or faster?

The same result can be given in two ways, which are easily mixed up:

$$\text{change of the time} = \frac{1}{S} - 1 \qquad\qquad S = \frac{1}{1 + \text{change of the time}}$$

| Change of the time | Speedup |
| ---: | ---: |
| −10 % | ×1.11 |
| −18.3 % | ×1.22 |
| −25.9 % | ×1.35 |
| −50 % | ×2 |
| −90 % | ×10 |

- Saving 50 % of the time is a speedup of 2, not of 1.5.
- Changes do not add up, speedups multiply: 10 % less, then again 10 % less, is 19 % less.
- A time can lose 100 % at most; a speedup has no limit of its own.

In this document a minus sign is a change of the time, and × is a speedup.

## What was measured

| | |
| --- | --- |
| Program | coretrace-stack-analyzer at [16bb977](https://github.com/CoreTrace/coretrace-stack-analyzer/tree/16bb977fc6445e1cbcbe2c4f54a0df240cb4f3a2), with compilerlib [v0.14.0](https://github.com/CoreTrace/coretrace-compiler/tree/e6c651183e2c1b7e75fb9c2324596807eab20378) |
| Input | its own 53 source files, with the options of its GitHub action and Docker image |
| Threads | 2 |
| Machine | a GitHub runner, Ubuntu 24.04, AMD EPYC 9V74, 4 virtual CPUs, in a cgroup of 4 CPUs and 6 GiB without swap |
| Repetitions | 10; within each, every build runs in turn, in an order that rotates (the LLVM of Fedora too, which this document leaves out) |
| Measures | [run 53197382507](https://github.com/CoreTrace/coretrace-compiler/actions/runs/53197382507), campaign `b9`, by the scripts of [9f8489b](https://github.com/CoreTrace/coretrace-compiler/tree/9f8489bbe0a04a999f6d725fca25b51625737b21/scripts/bench) |
| apt | `1:20.1.8~++20250804090239+87f0227cb601-1~exp1~20250804210352.139` |
| R2 | [run 53060182071](https://github.com/CoreTrace/coretrace-compiler/actions/runs/53060182071), at [fd44ddd](https://github.com/CoreTrace/coretrace-compiler/tree/fd44ddda37701470f0188bb75821df5418c879c7) |
| R4 | [run 53193262632](https://github.com/CoreTrace/coretrace-compiler/actions/runs/53193262632), at [9f8489b](https://github.com/CoreTrace/coretrace-compiler/tree/9f8489bbe0a04a999f6d725fca25b51625737b21) |

The **load** goes from the start of the process to the moment when all the modules are in memory and
what compiled them is released. The **rest** is everything after it. Every run gave the same report.

Medians of the 10 runs:

<!-- data: where -->
| Build | Whole run | Load | Rest | of which summaries | of which modules | of which other | Share of the load, *p* |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| apt | 148.6 s | 60.5 s | 88.0 s | 57.9 s | 24.2 s | 5.9 s | 40.7 % |
| R2 | 137.4 s | 49.4 s | 87.9 s | 57.8 s | 24.2 s | 5.8 s | 36.0 % |
| R4 | 132.3 s | 44.9 s | 87.6 s | 57.6 s | 24.2 s | 5.8 s | 33.8 % |
<!-- end -->

The load goes from 60 to 45 seconds. The rest does not move, and weighs more and more.

## The calculation, step by step

With the medians of *p* and *s*:

<!-- data: steps -->
```text
apt to R2: p = 0.407, s = 1.224
  S = 1 / ((1 - 0.407) + 0.407 / 1.224)
    = 1 / (0.5930 + 0.3325)
    = 1.0805
  change of the time = 1 / 1.0805 - 1 = -7.45 %

apt to R4: p = 0.407, s = 1.350
  S = 1 / ((1 - 0.407) + 0.407 / 1.350)
    = 1 / (0.5930 + 0.3015)
    = 1.1180
  change of the time = 1 / 1.1180 - 1 = -10.55 %

R2 to R4: p = 0.360, s = 1.102
  S = 1 / ((1 - 0.360) + 0.360 / 1.102)
    = 1 / (0.6400 + 0.3267)
    = 1.0345
  change of the time = 1 / 1.0345 - 1 = -3.33 %
```
<!-- end -->

## Prediction and observation

Here the law is applied to each repetition with its own *p* and *s*, and the two builds are compared
within the repetition. Each figure is the centre of these ten differences, with its 95 % interval. It
can differ by 0.2 points from what the medians above give.

<!-- data: against -->
| Comparison | Load, *s* | Predicted | Observed | Predicted | Observed | Gap: change of the rest |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| apt → R2 | ×1.224 | −7.46 [−7.74; −7.14] % | −7.71 [−8.03; −7.23] % | −11.1 s | −11.5 s | −0.39 [−0.62; +0.17] s |
| apt → R4 | ×1.350 | −10.53 [−10.75; −10.35] % | −10.90 [−11.20; −10.59] % | −15.6 s | −16.2 s | −0.44 [−0.84; −0.10] s |
| R2 → R4 | ×1.102 | −3.35 [−3.59; −3.12] % | −3.48 [−3.74; −3.19] % | −4.6 s | −4.8 s | −0.15 [−0.52; +0.21] s |
<!-- end -->

**The law predicts what we observe, to half a second out of more than two minutes.** The gap is, by
construction, what the rest gained or lost, which the law takes for zero. It is always on the same
side: the rest gains a little too, since it also calls LLVM, to walk the modules. From apt, this is
at most 0.5 % of the rest in every run of this document, and it is not always visible: with R2 in
this run, and from R2 to R4, its interval holds 0.

This also shows what BOLT brought, and why it weighs less than it seems: R4 makes the load 9 % shorter
than R2's, and the run only 3.5 % shorter.

![Amdahl's law for the share of the load with apt, its ceiling, and the two builds](amdahl-law-curve.svg)

Both builds are on the steep part of the curve. It flattens quickly: a load 4 times faster than apt's,
which no one has built, would already give three quarters of what an infinitely fast one would.

## The ceilings

<!-- data: ceilings -->
| Starting from | *p* | Highest speedup, 1 / (1 − *p*) | Largest change of the time | Time that is left |
| --- | ---: | ---: | ---: | ---: |
| apt | 40.7 % | ×1.69 | −40.7 % | 88.0 s |
| R2 | 36.0 % | ×1.56 | −36.0 % | 87.9 s |
| R4 | 33.8 % | ×1.51 | −33.8 % | 87.6 s |
<!-- end -->

Each improvement of LLVM lowers the ceiling of the next one, because the load weighs less: this is the
law's way of saying that the same effort brings less and less.

## On other machines

The time of a run depends on the machine, and so does *p*. The prediction holds on the three others
where R2 was compared with apt:

<!-- data: machines -->
| Run | Options | Processor | *p* | *s* | Predicted | Observed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [53197382507](https://github.com/CoreTrace/coretrace-compiler/actions/runs/53197382507) | default | AMD EPYC 9V74 80-Core | 0.407 | ×1.224 | −7.5 [−7.7; −7.1] % | −7.7 [−8.0; −7.2] % |
| [53072045328](https://github.com/CoreTrace/coretrace-compiler/actions/runs/53072045328) | default | AMD EPYC 9V74 80-Core | 0.403 | ×1.238 | −7.8 [−7.9; −7.7] % | −7.9 [−8.1; −7.7] % |
| [53072045328](https://github.com/CoreTrace/coretrace-compiler/actions/runs/53072045328) | Docker options | AMD EPYC 9V45 96-Core | 0.384 | ×1.185 | −6.0 [−6.2; −5.8] % | −6.3 [−6.6; −6.1] % |
| [53080825930](https://github.com/CoreTrace/coretrace-compiler/actions/runs/53080825930) | default | AMD EPYC 7763 64-Core | 0.436 | ×1.316 | −10.4 [−10.6; −10.3] % | −10.6 [−10.9; −10.4] % |
<!-- end -->

## Projections: nothing in this section was measured

The same law tells what a change *somewhere else* would be worth. These figures start from R2. **They
are calculations, not results**: no such change exists, and nothing says how much faster these parts
can really become.

<!-- data: projected -->
| What becomes faster | Share of R2's run, *p* | ×1.1 | ×1.5 | ×2 | it takes no time |
| --- | ---: | ---: | ---: | ---: | ---: |
| the load (LLVM) | 36.0 % | 133 s (−3 %) | 121 s (−12 %) | 113 s (−18 %) | 88 s (−36 %) |
| the cross-file summaries | 42.1 % | 132 s (−4 %) | 118 s (−14 %) | 108 s (−21 %) | 80 s (−42 %) |
| `ownership::solve`, estimated share | 39.9 % | 132 s (−4 %) | 119 s (−13 %) | 110 s (−20 %) | 83 s (−40 %) |
| the copies in `solve`, estimated share | 17.0 % | 135 s (−2 %) | 130 s (−6 %) | 126 s (−9 %) | 114 s (−17 %) |
<!-- end -->

![Calculated time of one run if one part became faster, starting from R2](amdahl-law-projections.svg)

- **The cross-file summaries** are a phase that the analyzer times itself: their share is measured,
  only the speedup is supposed. They are computed in four passes over the modules, and passes 2 to 4
  take about 27 % of a run with apt, which bounds what could be saved by analyzing again only what changed
  ([coretrace-stack-analyzer#305](https://github.com/CoreTrace/coretrace-stack-analyzer/issues/305)).
- **`ownership::solve`** is the function where the summaries and the analysis of the modules spend most
  of their time. Its share is itself an estimate: 71.6 % and 55.5 % of these two phases in a profile
  taken on macOS, applied to times measured on Linux. About half of it copies the state of the
  function, which bounds what removing copies could save
  ([coretrace-stack-analyzer#304](https://github.com/CoreTrace/coretrace-stack-analyzer/issues/304)).
  A profile on Linux has to come first.
- **These lines overlap and do not add up.** Most of the time of the summaries *is* `solve`, and the
  copies are a part of `solve`.

## What this supposes, and its limits

- **Only the load changes.** This is the law's one hypothesis, and the gap above measures how wrong it
  is: about half a percent of the rest.
- **The share is a share of elapsed time**, at 2 threads. The load runs on both, most of the rest on
  one: with another number of threads, *p* is another one, and so are the ceilings.
- **One program, one input.** An analysis without cross-file summaries, or a project whose files are
  slow to compile and quick to analyze, has a larger *p* and gains more. Programs that only compile are
  nearly all load: R2 makes them 16 to 22 % shorter, and R4 20 to 28 %, in the same run.
- **A few processors**, all of them AMD, on shared machines. Pairing the runs removes most of what
  neighbours cause, not what is specific to a processor.
- **The ceilings are limits of the calculation**, not goals: no load takes no time.
- **The intervals** treat the ten repetitions of one machine. They do not say how the result varies
  from one machine to another; the table of the other machines gives an idea of it.

## What follows for the architecture

1. **An optimized LLVM is worth having once, not chasing.** R2 already has seven tenths of what R4
   gains on apt. Each further step brings less, for more work.
2. **The next large gain is in the analyzer.** Making the cross-file summaries 1.5 times faster would
   save more than R4 did on apt, with no LLVM to build or to maintain.
3. **The two are independent.** LLVM shortens the load, the analyzer's code the rest, and each can be
   delivered without the other. The gains of both can be had, and each makes the other weigh more:
   once the rest is shorter, *p* rises and LLVM matters again.
4. **Measure the share before optimizing.** A part that takes 5 % of the time cannot give more than
   5 %, whatever is done to it. `--timing` gives the shares of the analyzer's phases.
5. **compilerlib is another case.** For a program that only compiles, nearly all the time is in LLVM:
   the same builds give it about two to three times what they give the analyzer.

## Computing it again

[`amdahl-law.csv`](amdahl-law.csv) has one line for each run of the analyzer: 90 of them, the 30 of
the main comparison and the 60 of the other machines. It is all that the tables and the figures need:

```sh
python3 docs/performance/amdahl-law.py          # checks this document against the data
python3 docs/performance/amdahl-law.py --write  # writes the tables and the figures again
```

| Column | Content |
| --- | --- |
| `run`, `campaign` | the GitHub run, and the campaign in it: `b9`, or `b9-docker` with the options of the Docker image |
| `processor`, `build`, `repetition` | lines of the same run, campaign and repetition are compared with one another |
| `total_s`, `load_s` | elapsed time of the run, and of its load |
| `summaries_s`, `modules_s` | elapsed time of the cross-file summaries and of the analysis of the modules, as the analyzer times them |
| `load_cpu_s`, `rest_cpu_s` | processor time of the load and of the rest |

GitHub deletes the artifacts of these runs after 90 days, and their logs in time. The data above do not
depend on them. To measure again, run the workflow `Benchmarks` of the experimental branch with the
suite `compilation`, the campaign `["b9"]`, and two builds: `llvm_before` for R2, `llvm_run` for R4.

[^1]: Gene M. Amdahl, "Validity of the single processor approach to achieving large scale computing
    capabilities", AFIPS Spring Joint Computer Conference, 1967,
    [doi:10.1145/1465482.1465560](https://doi.org/10.1145/1465482.1465560).
