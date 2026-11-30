Strategy notes (general proof-refactoring objectives):

Length reduction and heartbeat reduction have equal weight. With version results unchanged,
one percentage point gained on either contributes the same amount to Combined.
Choose the next experiment using expected net score gain, remaining improvement space and
attempt cost. A reduction already near 100% has little remaining headroom; do not keep
optimizing that metric solely because previous changes improved it. More headroom does not
establish that an improvement is achievable. Accept a regression in one metric when the
measured combined trade-off improves, including version compatibility. Unknown measurements
remain unknown; use the shared comparison rule when Combined is unavailable.

Version robustness: prefer long-standing lemma names and standard tactics over recently added
syntax or renamed lemmas; avoid depending on auto-generated hypothesis names.
