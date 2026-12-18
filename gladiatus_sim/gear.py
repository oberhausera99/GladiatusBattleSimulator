"""Equipment optimiser for a mercenary: which items to forge for the 9 slots.

Item data and the item/character stat formulas come from https://github.com/Djongov/gladiatus-fansite
(MIT, see data/gear/NOTICE.txt). The combat part is our own simulator.

Why this is tractable: every item adds a fixed vector of stats (flat stats, percent of the
*base* attribute rounded per item, armour, damage, life ...), so the equipment of the 9 slots
is a sum of independent per-slot vectors. Only the final stats are non-linear (attribute caps,
floors, crit/block conversion). The search is therefore a coordinate ascent: all candidates of
one slot are scored at once (numpy) with the other eight slots fixed, slot after slot, until
nothing improves; from several random starts. The best builds are then checked with real
battle simulations.
"""
from __future__ import annotations

import json
import math
import os
import random
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from .fighter import Fighter

DATA = os.path.join(os.path.dirname(__file__), "data", "gear")
RARITY = {"green": 1.0, "blue": 1.15, "purple": 1.30, "orange": 1.50, "red": 1.75}
RARITY_CONDITIONED = {"green": 1.15, "blue": 1.30, "purple": 1.50, "orange": 1.75, "red": 2.0}

# the nine slots: (slot name, base item type)
SLOTS = (("weapon", "weapons"), ("shield", "shields"), ("helmet", "helmets"), ("chest", "armour"),
         ("gloves", "gloves"), ("shoes", "shoes"), ("amulet", "amulets"), ("ring1", "rings"), ("ring2", "rings"))
ATTRS = ("strength", "dexterity", "agility", "constitution", "charisma", "intelligence")
# the percent part of these stats does not work on these item types (as in the game)
RESTRICTED_PERCENT = {"shields": "charisma", "armour": "agility", "shoes": "dexterity",
                      "rings": "strength", "amulets": "strength"}
# columns of the per-item stat vector
COLS = ("dmin", "dmax", "armour", "strength", "dexterity", "agility", "constitution", "charisma",
        "intelligence", "crit", "block", "hardening", "health", "threat")
CI = {c: i for i, c in enumerate(COLS)}


def _load(name):
    with open(os.path.join(DATA, name), encoding="utf-8") as fh:
        return json.load(fh)


def _round_half_up(x):
    return np.floor(x + 0.5)


def _round_away(x):
    return np.sign(x) * np.floor(np.abs(x) + 0.5)


@dataclass
class Merc:
    """A mercenary without equipment (the base values of the character sheet)."""
    level: int
    life: float                     # life of the contract (no equipment)
    strength: float
    dexterity: float                # "Ügyesség" / Skill
    agility: float
    constitution: float
    charisma: float
    intelligence: float
    life_per_constitution: float = 15.0   # life every point of Constitution from items gives a mercenary

    def base(self, a: str) -> float:
        return getattr(self, a)

    def cap(self, a: str) -> float:
        b = self.base(a)
        return math.floor(b * 1.53) + self.level      # measured on a real level 371 mercenary


@dataclass
class Candidate:
    base: dict
    prefix: Optional[dict]
    suffix: Optional[dict]
    rarity: str

    @property
    def name(self) -> str:
        suf = self.suffix["name"] if self.suffix and not (100 <= self.suffix["id"] <= 108) else ""
        return " ".join(x for x in (self.prefix["name"] if self.prefix else "", self.base["name"], suf) if x)

    @property
    def level(self) -> int:
        return (self.base.get("level") or 0) + (self.prefix["level"] if self.prefix else 0) + \
               (self.suffix["level"] if self.suffix else 0)


class GearData:
    def __init__(self, rarity: str = "red", conditioned: bool = False):
        self.rarity = rarity
        self.mult = (RARITY_CONDITIONED if conditioned else RARITY)[rarity]
        self.bases = _load("bases.json")
        self.prefixes = {x["id"]: x for x in _load("prefixes.json")}
        self.suffixes = {x["id"]: x for x in _load("suffixes.json")}
        self.goods = {x["id"]: x for x in _load("forging-goods.json")}
        recipes = _load("prefixes_suffixes_recipes.json")
        # every prefix x suffix combination can be forged in the game (the fansite's recipe file only
        # lacks the combined recipes of the newest affixes, so it is not used to decide what exists)
        pairs = []
        for a in [0] + list(self.prefixes):
            pa = self.prefixes.get(a) if a else None
            if pa and pa.get("underworld"):
                continue
            for b in [0] + list(self.suffixes):
                sb = self.suffixes.get(b) if b else None
                if (not a and not b) or (sb and sb.get("underworld")):
                    continue
                pairs.append((a, b))
        self.recipes = recipes
        self.pairs = pairs
        self._pair_arrays()

    # ---------------------------------------------------------------- pair arrays
    def _pair_arrays(self):
        n = len(self.pairs)
        self.p_level = np.zeros(n)
        self.s_level = np.zeros(n)
        stat_names = ("damage", "armour", "strength", "dexterity", "agility", "constitution", "charisma",
                      "intelligence", "health", "critical_attack_value", "block_value", "hardening_value", "threat")
        self.flat = {s: np.zeros(n) for s in stat_names}
        self.pct = {s: np.zeros(n) for s in stat_names}
        for i, (a, b) in enumerate(self.pairs):
            for aff, lv in ((self.prefixes.get(a), self.p_level), (self.suffixes.get(b), self.s_level)):
                if not aff:
                    continue
                lv[i] = aff["level"]
                for st, v in aff["stats"].items():
                    if st in self.flat:
                        self.flat[st][i] += v.get("flat", 0)
                        self.pct[st][i] += v.get("percent", 0)

    # ------------------------------------------------------------------ vectors
    def slot_vectors(self, btype: str, merc: Merc) -> Tuple[np.ndarray, List[Tuple[dict, int]]]:
        """Stat vectors of every craftable item of one base type: array (N, len(COLS)) and the
        (base, pair index) of every row."""
        m = self.mult
        bases = [b for b in self.bases if b["type"] == btype]
        pl, sl = self.p_level, self.s_level
        tot_lvl = pl + sl
        # stats after rarity scaling (flat: truncate, percent: round away from zero)
        flat = {s: np.trunc(v * m) for s, v in self.flat.items()}
        pct = {s: _round_away(v * m) for s, v in self.pct.items()}
        restricted = RESTRICTED_PERCENT.get(btype)
        if restricted:
            pct[restricted] = np.zeros_like(pct[restricted])
        eff = {}
        for a in ATTRS:
            eff[a] = flat[a] + _round_half_up(merc.base(a) * pct[a] / 100.0)
        crit, block, hard = flat["critical_attack_value"], flat["block_value"], flat["hardening_value"]
        health, threat = flat["health"], flat["threat"]
        rows, index = [], []
        for base in bases:
            n = len(self.pairs)
            v = np.zeros((n, len(COLS)))
            lv_item = (base.get("level") or 0) + tot_lvl
            dscroll = self.flat["damage"]                  # damage from the scroll (before rarity)
            if base.get("damageMin") is not None:           # weapon
                lm = tot_lvl + 1
                scale = (lm - 1) + np.floor((lm - 1) / 5)
                bmin = np.ceil((base["damageMin"] + (scale - 1)) + 2 * dscroll) + 1 + base.get("damageMinOffset", 0)
                bmax = np.floor(lm / 2) + 2 * np.floor((lm - 1) / 2) + base["damageMax"] + 2 * dscroll
                v[:, CI["dmin"]] = np.floor(bmin * m)
                v[:, CI["dmax"]] = np.floor(bmax * m)
                v[:, CI["armour"]] = flat["armour"]          # prefix armour on weapons
            elif base.get("armour") is not None:           # armour piece
                if btype == "gloves":
                    calc = base["armour"] + (3 + tot_lvl * 3 / 200) * tot_lvl
                elif btype == "shoes":
                    calc = base["armour"] + (6 + tot_lvl * 3 / 100) * tot_lvl
                elif btype == "helmets":
                    calc = base["armour"] + (5 + tot_lvl / 40) * tot_lvl
                else:
                    calc = base["armour"] + (10 + pl / 20 + sl / 20) * tot_lvl
                v[:, CI["armour"]] = np.floor((np.floor(calc) + self.flat["armour"]) * m)
            else:                                           # jewellery
                v[:, CI["armour"]] = flat["armour"]
            if base.get("damageMin") is None:
                v[:, CI["dmin"]] = flat["damage"]            # flat damage of non-weapons
                v[:, CI["dmax"]] = flat["damage"]
            for a in ATTRS:
                v[:, CI[a]] = eff[a]
            v[:, CI["crit"]], v[:, CI["block"]], v[:, CI["hardening"]] = crit, block, hard
            v[:, CI["health"]], v[:, CI["threat"]] = health, threat
            rows.append(v)
            index.extend((base, i) for i in range(n))
        return np.vstack(rows), index


# --------------------------------------------------------------------- evaluation
@dataclass
class Enemy:
    """What the merc fights: one reference opponent (arena style 1v1 numbers)."""
    level: float
    life: float
    dexterity: float
    agility: float
    charisma: float
    intelligence: float
    armour: float
    dmin: float
    dmax: float
    crit: float            # crit chance %
    block: float           # block chance % against our merc
    avoid_crit: float = 10.0


def reference_target() -> Enemy:
    """The enemy main character, which a dps mercenary hits ~96 % of the time (Durham of the
    calibration report examples/turma_report_114889279.json)."""
    return Enemy(level=388, life=88883, dexterity=4268, agility=3298, charisma=2780, intelligence=3298,
                 armour=109337, dmin=2293, dmax=2531, crit=27, block=50, avoid_crit=25)


def reference_attacker() -> Enemy:
    """What hits our mercenary: average of the three attacking Samnits of the same team."""
    return Enemy(level=375, life=41600, dexterity=2406, agility=1629, charisma=1271, intelligence=1291,
                 armour=104600, dmin=2164, dmax=2402, crit=22, block=50, avoid_crit=22)


def reference_enemy():
    return reference_target(), reference_attacker()


def _absorb(armour):
    lo = np.floor(armour / 66) - np.floor((armour - 66) / 660 + 1)
    hi = np.floor(armour / 66) + np.floor(armour / 660)
    return np.maximum(lo, 0), np.maximum(hi, lo)


def combat(total: np.ndarray, merc: Merc):
    """Final stats from the summed item vectors (rows): caps, floors, conversions."""
    t = {c: total[..., i] for c, i in CI.items()}
    fin = {}
    for a in ATTRS:
        fin[a] = np.clip(merc.base(a) + t[a], 1, merc.cap(a))
    st = {a: fin[a] for a in ATTRS}
    st["life"] = np.maximum(merc.life + merc.life_per_constitution * (fin["constitution"] - merc.base("constitution")) + t["health"], 1)
    st["armour"] = t["armour"]
    st["dmin"] = t["dmin"] + np.floor(fin["strength"] / 10)
    st["dmax"] = t["dmax"] + np.floor(fin["strength"] / 10)
    k = 52.0 / (merc.level - 8)
    st["crit_pct"] = np.minimum(_round_half_up((np.floor(fin["dexterity"] / 10) + t["crit"]) * k / 5), 50)
    st["block_pct"] = np.minimum(_round_half_up((np.floor(fin["strength"] / 10) + t["block"]) * k / 6), 50)
    st["avoid_pct"] = np.minimum(_round_half_up((np.floor(fin["agility"] / 10) + t["hardening"]) * k / 4), 25)
    st["threat"] = t["threat"]
    return st


def _exp_over(x0, x1, a0, a1):
    """E[max(0, X - A)] for X ~ U[x0, x1] (damage) and A ~ U[a0, a1] (absorbed damage), exactly."""
    w = np.maximum(a1 - a0, 1e-6)
    abar = (a0 + a1) / 2

    def G(u):      # integral of F(u) = E[(u - A)+]
        mid = (u - a0) ** 3 / (6 * w)
        hi = w * w / 6 + ((u - abar) ** 2 - w * w / 4) / 2
        return np.where(u <= a0, 0.0, np.where(u <= a1, mid, hi))
    span = np.maximum(x1 - x0, 1e-6)
    return (G(x1) - G(x0)) / span


def hit_damage(dmin, dmax, armour, crit, avoid, block):
    """Average damage of one landed hit after armour, as the engine rolls it: a crit (chance `crit`,
    undone with chance `avoid`) doubles the damage, a block halves it (both before the armour absorbs
    its share, and the result never drops below 0)."""
    lo, hi = _absorb(armour)
    pc = np.clip(crit, 0, 50) / 100 * (1 - np.clip(avoid, 0, 25) / 100)
    pb = np.clip(block, 0, 50) / 100
    e = lambda m: _exp_over(dmin * m, dmax * m, lo, hi)
    return pc * (pb * e(1.0) + (1 - pb) * e(2.0)) + (1 - pc) * (pb * e(0.5) + (1 - pb) * e(1.0))


# Calibration of the damage a mercenary takes (examples/turma_report_114889279.json, Aveloca's team,
# merc "Samnit A2", simulated with different Threat values): its share of the enemy swings follows
# threat / (threat + 4461); a defender with the stats of A2 takes THREAT_K x share damage per battle.
THREAT_W = 4461.0
THREAT_K = 29553.0
REF_DEFENDER = dict(agility=1778.0, charisma=1259.0, intelligence=1338.0, armour=99300.0, block_pct=50.0,
                    avoid_pct=6.0)


def _damage_per_swing(att: Enemy, agility, charisma, intelligence, armour, block_pct, avoid_pct):
    hit = np.floor(att.dexterity / (att.dexterity + agility) * 100) / 100
    dbl = np.minimum(np.floor(att.charisma * att.dexterity / (agility * intelligence) * 10 + 0.5), 100) / 100
    return hit * (1 + dbl) * hit_damage(att.dmin, att.dmax, armour, att.crit, avoid_pct, block_pct)


def score(st: dict, merc: Merc, enemy, rounds: int = 50, cost_weight: float = 1.0):
    """Net points a mercenary brings to its team in one battle against the reference enemy.

    A Circus Turma is decided on points (damage dealt + half of the effective healing), so:
    + the damage it deals: swings (50 rounds, it hits the enemy main char ~96 % of the time) x
      hit chance x (1 + double hit) x damage of a hit after the enemy's armour absorbed its share;
    - the extra damage the enemy gets from it compared to a defender with the stats of the reference
      mercenary (the swings it attracts depend on its Threat); the damage it takes only costs the team
      what the same swings would not have done to the others;
    and the merc stops dealing damage when it would die (safety factor 2 on the expected damage)."""
    e, att = enemy                      # (what we hit, what hits us)
    hit = np.floor(st["dexterity"] / (st["dexterity"] + e.agility) * 100) / 100
    dbl = np.minimum(np.floor(st["charisma"] * st["dexterity"] / (e.agility * e.intelligence) * 10 + 0.5), 100) / 100
    per_hit = hit_damage(st["dmin"], st["dmax"], e.armour, st["crit_pct"], e.avoid_crit, e.block)
    dealt = rounds * hit * (1 + dbl) * per_hit
    d_m = _damage_per_swing(att, st["agility"], st["charisma"], st["intelligence"], st["armour"],
                            st["block_pct"], st["avoid_pct"])
    d_ref = _damage_per_swing(att, **REF_DEFENDER)
    t = np.maximum(st["threat"], 1.0)
    share = t / (t + THREAT_W)
    taken = THREAT_K * share * d_m / d_ref
    cost = taken - THREAT_K * share
    survive = np.minimum(1.0, st["life"] / (2.0 * taken))
    return dealt * survive - cost_weight * cost


def to_fighter(st: dict, merc: Merc, name: str = "merc", role: str = "dps") -> Fighter:
    g = lambda k: float(np.asarray(st[k]).reshape(-1)[0])
    f = Fighter(name=name, level=merc.level, life=g("life"), skill=g("dexterity"), agility=g("agility"),
                charisma=g("charisma"), intelligence=g("intelligence"), armor=g("armour"),
                damage=(g("dmin"), g("dmax")), role=role, threat=g("threat") + math.floor(0.7 * g("charisma")))
    f.critical_chance = g("crit_pct")
    f.block_chance = g("block_pct")
    f.avoid_critical_chance = g("avoid_pct")
    return f


# ------------------------------------------------------------------------- search
@dataclass
class Build:
    items: List[Candidate]
    total: np.ndarray
    value: float
    stats: dict

    def describe(self) -> List[str]:
        return [f"{slot:7s} {c.name}  (szint {c.level})" for (slot, _), c in zip(SLOTS, self.items)]


class Optimizer:
    def __init__(self, merc: Merc, enemy=None, rarity: str = "red",
                 conditioned: bool = False, data: Optional[GearData] = None, max_item_level: Optional[int] = None,
                 weapon_enchant: float = 0.0, armour_enchant: float = 0.0):
        self.merc = merc
        self.enemy = enemy or reference_enemy()
        self.data = data or GearData(rarity, conditioned)
        self.max_item_level = max_item_level if max_item_level is not None else merc.level + 16
        self.vecs: Dict[str, np.ndarray] = {}
        self.index: Dict[str, list] = {}
        for _, bt in SLOTS:
            if bt in self.vecs:
                continue
            v, idx = self.data.slot_vectors(bt, merc)
            lvl = np.array([(b.get("level") or 0) + self.data.p_level[i] + self.data.s_level[i] for b, i in idx])
            ok = lvl <= self.max_item_level
            v = v[ok].copy()
            if bt == "weapons":              # grindstone: flat damage on the weapon
                v[:, COLS.index("dmin")] += weapon_enchant
                v[:, COLS.index("dmax")] += weapon_enchant
            elif bt not in ("rings", "amulets"):   # protective gear enchant: flat armour
                v[:, COLS.index("armour")] += armour_enchant
            self.vecs[bt] = v
            self.index[bt] = [x for x, keep in zip(idx, ok) if keep]

    def candidate(self, btype: str, row: int) -> Candidate:
        base, i = self.index[btype][row]
        a, b = self.data.pairs[i]
        return Candidate(base, self.data.prefixes.get(a) if a else None, self.data.suffixes.get(b) if b else None,
                         self.data.rarity)

    def value(self, total: np.ndarray) -> np.ndarray:
        return score(combat(total, self.merc), self.merc, self.enemy, cost_weight=getattr(self, 'cost_weight', 1.0))

    def ascend(self, rows: List[int], max_rounds: int = 12) -> Tuple[List[int], float]:
        total = sum(self.vecs[bt][r] for (_, bt), r in zip(SLOTS, rows))
        best = float(self.value(total))
        for _ in range(max_rounds):
            changed = False
            for k, (_, bt) in enumerate(SLOTS):
                rest = total - self.vecs[bt][rows[k]]
                vals = self.value(rest[None, :] + self.vecs[bt])
                j = int(np.argmax(vals))
                if vals[j] > best + 1e-9:
                    best, rows[k], changed = float(vals[j]), j, True
                    total = rest + self.vecs[bt][j]
            if not changed:
                break
        return rows, best

    def typical_total(self) -> np.ndarray:
        """A plausible summed item vector of a well equipped mercenary of this level (attributes at their
        caps, a weapon of about the level's damage, ~100k armour): where the gradients are taken."""
        t = np.zeros(len(COLS))
        for a in ATTRS:
            t[CI[a]] = self.merc.cap(a) - self.merc.base(a)
        t[CI["dmin"]] = t[CI["dmax"]] = 2000
        t[CI["dmax"]] += 230
        t[CI["armour"]] = 100000
        t[CI["crit"]] = 800
        t[CI["block"]] = 250
        t[CI["hardening"]] = 100
        t[CI["health"]] = 10000
        t[CI["threat"]] = 1000
        return t

    def gradient(self, total: np.ndarray) -> np.ndarray:
        """Numerical gradient of the score with respect to the summed item vector (central, +-5 % scale)."""
        g = np.zeros(len(COLS))
        for i in range(len(COLS)):
            h = max(abs(total[i]) * 0.02, 5.0)
            up, dn = total.copy(), total.copy()
            up[i] += h
            dn[i] -= h
            g[i] = (float(self.value(up)) - float(self.value(dn))) / (2 * h)
        return g

    def linear_start(self, total0: np.ndarray, rounds: int = 6) -> List[int]:
        """Frank-Wolfe style start: pick, slot by slot, the item that is best for the gradient at the
        current total, and move the total towards it."""
        rows = [0] * len(SLOTS)
        total = total0.copy()
        best_rows, best = None, -1.0
        for it in range(rounds):
            g = self.gradient(total)
            rows = [int(np.argmax(self.vecs[bt] @ g)) for _, bt in SLOTS]
            new = sum(self.vecs[bt][r] for (_, bt), r in zip(SLOTS, rows))
            val = float(self.value(new))
            if val > best:
                best, best_rows = val, list(rows)
            total = 0.5 * total + 0.5 * new
        return best_rows

    def search(self, starts: int = 12, seed: int = 1, progress=None, total0: Optional[np.ndarray] = None) -> List[Build]:
        """Several starts: the first from the linearised problem, the others from perturbed gradients."""
        rng = random.Random(seed)
        found: Dict[tuple, Build] = {}
        base_total = total0 if total0 is not None else self.typical_total()
        for s in range(starts):
            if s == 0:
                rows = self.linear_start(base_total)
            else:
                jitter = np.array([rng.uniform(0.6, 1.4) for _ in COLS])
                rows = self.linear_start(base_total * jitter + np.array([rng.uniform(0, 300) for _ in COLS]) * (s % 3))
            rows, val = self.ascend(rows)
            key = tuple(self.candidate(bt, r).name for (_, bt), r in zip(SLOTS, rows))
            if key not in found:
                total = sum(self.vecs[bt][r] for (_, bt), r in zip(SLOTS, rows))
                found[key] = Build([self.candidate(bt, r) for (_, bt), r in zip(SLOTS, rows)], total, val,
                                   combat(total, self.merc))
            if progress:
                progress(f"{s + 1}/{starts}: {val:.0f}")
        return sorted(found.values(), key=lambda b: -b.value)

    def materials(self, build: Build) -> Dict[str, int]:
        need: Dict[str, int] = {}
        for c in build.items:
            for m, n in c.base.get("materials", {}).items():
                need[m] = need.get(m, 0) + n
            a = c.prefix["id"] if c.prefix else 0
            b = c.suffix["id"] if c.suffix else 0
            rec = self.data.recipes.get(f"{a}-{b}")
            if rec is None:      # newest affixes: no combined recipe known, add the single ones (approximation)
                for aff in (c.prefix, c.suffix):
                    for m, n in (aff or {}).get("materials", {}).items():
                        need[m] = need.get(m, 0) + n
                continue
            for gid, n in rec.items():
                name = self.data.goods.get(int(gid), {}).get("name", f"#{gid}")
                need[name] = need.get(name, 0) + n
        return need
