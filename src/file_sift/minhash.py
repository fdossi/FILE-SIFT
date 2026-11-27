"""Pure-Python 64-permutation MinHash and Locality-Sensitive Hashing (LSH) index."""

import hashlib
import random
from collections import defaultdict

NUM_PERMUTATIONS = 64
LSH_BANDS = 16
LSH_ROWS = 4
MERSENNE_PRIME = (1 << 61) - 1  # 2305843009213693951

# Deterministic permutation coefficients shared across processes and runs
_RNG = random.Random(0x5F17E51F)
_PERM_A: tuple[int, ...] = tuple(_RNG.randint(1, MERSENNE_PRIME - 1) for _ in range(NUM_PERMUTATIONS))
_PERM_B: tuple[int, ...] = tuple(_RNG.randint(0, MERSENNE_PRIME - 1) for _ in range(NUM_PERMUTATIONS))


def hash_shingle_64(shingle: str) -> int:
    """Deterministic 61-bit hash for a text shingle using BLAKE2b (process-independent)."""
    digest = hashlib.blake2b(shingle.encode("utf-8"), digest_size=8).digest()
    val = int.from_bytes(digest, "little") & MERSENNE_PRIME
    return 0 if val == MERSENNE_PRIME else val


def compute_minhash_signature(shingles: set[int]) -> tuple[int, ...]:
    """Compute a 64-permutation MinHash signature from a set of integer shingles."""
    if not shingles:
        return ()
    p = MERSENNE_PRIME
    # Convert once to a list for faster iteration across 64 permutations
    shingle_list = list(shingles)
    sig: list[int] = []
    for a, b in zip(_PERM_A, _PERM_B):
        min_val = p
        for x in shingle_list:
            hv = (a * x + b) % p
            if hv < min_val:
                min_val = hv
        sig.append(min_val)
    return tuple(sig)


class MinHashLSHIndex:
    """Banded Locality-Sensitive Hashing index (default: 16 bands x 4 rows = 64 perms)."""

    def __init__(self, bands: int = LSH_BANDS, rows: int = LSH_ROWS):
        if bands * rows != NUM_PERMUTATIONS:
            raise ValueError(
                f"bands ({bands}) * rows ({rows}) must equal NUM_PERMUTATIONS ({NUM_PERMUTATIONS})"
            )
        self.bands = bands
        self.rows = rows
        self._buckets: list[dict[tuple[int, ...], list[int]]] = [
            defaultdict(list) for _ in range(bands)
        ]

    def add(self, doc_id: int, signature: tuple[int, ...] | list[int]) -> None:
        if len(signature) != NUM_PERMUTATIONS:
            return
        rows = self.rows
        for band_idx in range(self.bands):
            start = band_idx * rows
            band_key = tuple(signature[start : start + rows])
            self._buckets[band_idx][band_key].append(doc_id)

    def candidate_pairs(self, component_fn=None) -> set[tuple[int, int]]:
        """Return unique candidate pairs (i, j) with i < j sharing at least one LSH band.

        If ``component_fn`` (e.g. ``uf.find``) is provided, only one representative per
        existing connected component is paired within each bucket to avoid O(K^2) blowups
        on clusters already merged by earlier tiers.
        """
        candidates: set[tuple[int, int]] = set()
        for band_map in self._buckets:
            for doc_ids in band_map.values():
                if len(doc_ids) < 2:
                    continue
                if component_fn is not None:
                    seen_roots: dict[int, int] = {}
                    for did in doc_ids:
                        root = component_fn(did)
                        if root not in seen_roots:
                            seen_roots[root] = did
                    reps = list(seen_roots.values())
                else:
                    reps = doc_ids

                m = len(reps)
                if m < 2:
                    continue
                for a in range(m):
                    ia = reps[a]
                    for b in range(a + 1, m):
                        ib = reps[b]
                        candidates.add((ia, ib) if ia < ib else (ib, ia))
        return candidates
