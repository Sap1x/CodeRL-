"""Conservative CI signatures. Do not persist raw logs or predict ownership."""
import hashlib
import re
from collections import Counter

PATTERNS = [
    ("dependency", r"ModuleNotFoundError|ImportError|cannot find module|no matching distribution", "Check lockfile and runner dependencies."),
    ("resource", r"no space left on device|out of memory|oomkilled|exit code 137", "Check runner disk and memory limits."),
    ("timeout", r"timeout(error)?\b|timed out", "Compare the slow step with a passing run before retrying."),
    ("test", r"AssertionError|^FAILED |(?:^|\s)FAIL(?:ED)?\s+test", "Re-run the failing case against the base commit."),
    ("compile", r"SyntaxError|error TS[0-9]+|compilation failed|cannot find symbol", "Check the first compiler diagnostic."),
    ("network", r"connection refused|ECONNRESET|name resolution", "Inspect dependency service health and runner connectivity."),
]


def triage(log):
    counts = Counter()
    for line in log[:512000].splitlines():
        for category, pattern, action in PATTERNS:
            if re.search(pattern, line[:1500], re.I):
                # The hash allows repeated diagnostics to be grouped without publishing the text.
                stable = re.sub(r"\b(?:[0-9a-f]{8,}|\d+)\b", "#", line[:500].lower())
                key = hashlib.sha256(stable.encode()).hexdigest()[:10]
                counts[(category, key, action)] += 1
                break
    return [dict(category=k[0], fingerprint=k[1], action=k[2], occurrences=n)
            for k, n in counts.most_common(40)]
