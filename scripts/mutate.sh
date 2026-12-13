#!/usr/bin/env bash
# Mutation testing. `diff` mutates what changed since the base branch, `full` mutates the whole code base.
# Fails under THRESHOLD (percent of mutants killed) and prints each surviving mutant as `survivor file:line`.
set -euo pipefail

mode="${1:-diff}"
threshold="${THRESHOLD:-80}"
out=reports/mutation
mkdir -p "$out"

# A repository with one commit, or without the base branch, has no diff to speak of: everything is new.
base=""
if [ "$mode" = diff ] && [ "$(git rev-list --count HEAD 2>/dev/null || echo 0)" -gt 1 ]; then
	for ref in "origin/${BASE:-main}" "${BASE:-main}"; do
		if base=$(git merge-base "$ref" HEAD 2>/dev/null); then break; fi
		base=""
	done
fi
[ -n "$base" ] || echo "mutation: full run"

changed() { # <extended regex>: changed and untracked files matching it
	{
		git diff --name-only --diff-filter=AMR "$base"
		git ls-files --others --exclude-standard
	} | sort -u | grep -E "$1" || true
}

gate() { # <killed> <total>
	if [ "$2" -eq 0 ]; then
		echo "mutation: nothing to mutate"
		exit 0
	fi
	score=$(($1 * 100 / $2))
	echo "mutation score: $score% ($1/$2 mutants killed, threshold $threshold%)"
	if [ "$score" -lt "$threshold" ]; then
		echo "mutation: below the threshold, kill the survivors listed above with tests" >&2
		exit 1
	fi
}

# shellcheck shell=bash disable=SC2154
# mutmut names a mutant after its module (src/pkg/mod.py: pkg.mod.x_func__mutmut_1) and keeps the verdicts of each
# source file in mutants/<file>.meta; only the .meta files of this run's sources are read, never stale ones.
if [ -n "$base" ]; then
	sources=$(changed '\.py$' | grep -vE '(^|/)(tests?/|test_[^/]*\.py$|[^/]*_test\.py$|conftest\.py$)' || true)
	[ -n "$sources" ] || gate 0 0
else
	sources=$(git ls-files --cached --others --exclude-standard -- '*.py')
fi
patterns=()
if [ -n "$base" ]; then
	# A mutant key is <module>.x_<function> or <module>.xǁ<Class>ǁ<method>.
	while IFS= read -r p; do patterns+=("$p"); done < <(printf '%s\n' "$sources" |
		sed -E 's|\.py$||; s|^src/||; s|/|.|g; s|\.__init__$||; s|$|.x*|')
fi
rc=0
uv run mutmut run ${patterns[@]+"${patterns[@]}"} >"$out/mutmut.log" 2>&1 || rc=$?
# mutmut exits 0 whatever survives, and asserts when no changed file holds a function to mutate: anything else is a broken run.
if [ "$rc" -ne 0 ] && grep -q 'Filtered for specific mutants, but nothing matches' "$out/mutmut.log"; then
	gate 0 0
fi
[ "$rc" -eq 0 ] || {
	tail -n 30 "$out/mutmut.log" >&2
	exit 1
}
metas=() outside=0
while IFS= read -r f; do
	if [ -f "mutants/$f.meta" ]; then metas+=("mutants/$f.meta"); else outside=$((outside + 1)); fi
done <<<"$sources"
[ -z "$base" ] || [ "$outside" -eq 0 ] || echo "mutation: $outside changed Python file(s) outside mutmut's source paths are not mutated"
[ "${#metas[@]}" -gt 0 ] || gate 0 0
# Exit codes from mutmut's status_by_exit_code: 0 survived, 5 and 33 no tests, 1 3 37 killed, 24 -24 36 152 255 timeout.
jq -r 'input_filename as $m | .source_span_by_key as $span | .exit_code_by_key | to_entries[]
	| select(.value == 0 or .value == 5 or .value == 33)
	| "survivor \($m | ltrimstr("mutants/") | rtrimstr(".meta")):\($span[.key][0] // 0) \(.key) (\(if .value == 0 then "survived" else "no tests" end))"' \
	"${metas[@]}"
count() { jq -s "[.[].exit_code_by_key[] | select(. != null and IN($1))] | length" "${metas[@]}"; }
killed='1, 3, 37, 24, -24, 36, 152, 255'
gate "$(count "$killed")" "$(count "$killed, 0, 5, 33")"
