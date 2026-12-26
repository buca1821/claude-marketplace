# performance-audit

Ad-hoc SwiftUI performance review for a **specific** view, feature, or theme (scroll, launch, memory). Complements the bundled **`performance-auditor`** agent (quality dimension **3.14**), which emits full `AUDIT_OUTPUT_SPEC` runs under `.claude-marketplace-audits/`. Use this command for tight loops; use **`/run-audits`** with scope `performance` (or `full`) when you want the spec-aligned agent output.

## Input

Target scope: `$ARGUMENTS`

Examples:
- `WorkoutListView` — audit a specific view
- `scrolling` — audit scroll performance
- `launch` — audit app launch time
- `memory` — audit memory usage
- (empty) — full app audit

## Process

### 1. Load the performance skill, when it is available

The skill `ios-swift-skills:performance` belongs to another plugin of this marketplace. If the session lists it, load it for its decision tree and profiling guidance. If the session does not, say so in one line and go on with step 2, which does not need it.

Based on the target, the skill provides the reference for:
- SwiftUI view debugging
- CLI profiling with xctrace
- Memory, energy, and launch diagnostics

### 2. Code-first review

Read the target files and check for known anti-patterns:

- [ ] Object creation in `body` (DateFormatter, NumberFormatter)
- [ ] Heavy computation in `body` (sorting, filtering)
- [ ] Large `ForEach` inside eager `VStack` (should be `LazyVStack`)
- [ ] Broad `@Observable` dependencies
- [ ] Unstable `.id()` values
- [ ] Images decoded on main thread
- [ ] Strong `self` kept alive by a stored `Task` across a long `await` / `sleep` (debounce, polling), or by a closure that `self` stores

### 3. Report findings

For each issue found:

```
**[Priority]: [File.swift:line]** — [description]
// Current: [problematic code]
// Suggested: [fix]
// Impact: [what improves]
```

### 4. Suggest profiling (if needed)

If code review is inconclusive, guide the user to profile with Instruments:

1. Build for Release (Cmd+I)
2. Select template (SwiftUI, Time Profiler, Allocations, etc.)
3. Reproduce the problematic interaction
4. Capture and analyze

Or use CLI:
```bash
xcrun xctrace record --template 'Time Profiler' --time-limit 60s --output /tmp/YourApp.trace --attach $(pgrep -x YourApp)
```

### 5. Summary

Provide:
- Top issues ordered by impact
- Quick wins (easy fixes)
- Recommendations for deeper investigation
