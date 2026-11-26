"""looting.py – Grabieże ładunku w drodze (opcjonalna warstwa, flaga --looting) i konwoje z eskortą (--escort, scenariusz F).

Model (hazard na kilometr):
  * Strefy ryzyka (config.LOOT_ZONES) to koła wokół przejść, przy których grabieże były najczęstsze (Kerem Shalom, Kissufim).
  * Każda krawędź, której środek leży w strefie, ma ryzyko lambda [1/km] x długość [km]. Poza strefami ryzyko jest zerowe.
  * Ciężarówka sumuje ryzyko przejechanych odcinków (H). Zostaje obrabowana, gdy H przekroczy jej próg E ~ Exp(1), losowany z góry.
    To jest zwykły proces Poissona wzdłuż trasy: P(grabież na trasie) = 1 - exp(-H_trasy). Objazd przez strefę zwiększa ryzyko,
    a trasa omijająca strefę je zmniejsza.
  * Jedno lambda dla wszystkich stref, dobrane tak, żeby ciężarówka jadąca planową trasą z Kerem Shalom była obrabowana
    z prawdopodobieństwem p = LOOT_SHARE (Reuters, październik 2024: 40% pomocy z Kerem Shalom rozgrabione):
        lambda = -ln(1 - p) / L,  L = średnia długość planowej trasy w strefach [km], ważona udziałami hubów.
  * Obrabowana ciężarówka stoi LOOT_DELAY_MIN, traci ułamek ładunku z U(LOOT_FRACTION) i jedzie dalej do hubu z resztą.
    Do zapasu hubu (warstwa popytu) trafia tylko to, co zostało.

Konwoje z eskortą (--escort): po odprawie ciężarówki czekają, aż zbierze się CONVOY_SIZE ciężarówek albo minie CONVOY_MAX_WAIT_MIN,
i jadą z ryzykiem pomnożonym przez ESCORT_RISK_FACTOR. Koszt: czekanie na konwój.

Losowania idą z osobnego generatora ([seed, 13]), więc włączenie grabieży nie zmienia pozostałych losowań.
"""
from __future__ import annotations

import math

import numpy as np

import config
import network


def loot_share(month: str) -> float:
    """Udział obrabowanych ciężarówek na planowej trasie z Kerem Shalom w danym miesiącu."""
    return config.LOOT_SHARE_BY_MONTH.get(month, config.LOOT_SHARE_DEFAULT)


def _zone_edges(G, zones_xy):
    """{(u, v): (strefa, długość w strefie [km])} dla krawędzi, których środek leży w którejś strefie."""
    out = {}
    for u, v, d in G.edges(data=True):
        x = (G.nodes[u]["x"] + G.nodes[v]["x"]) / 2
        y = (G.nodes[u]["y"] + G.nodes[v]["y"]) / 2
        for name, (cx, cy, r) in zones_xy.items():
            if (x - cx) ** 2 + (y - cy) ** 2 <= r * r:
                km = min(e["length"] for e in G[u][v].values()) / 1000
                out[(u, v)] = (name, km)
                break
    return out


def build_hazard(G, routes, shares, month, quiet=False):
    """Zwraca {(u, v): ryzyko krawędzi} (lambda x km).

    Jedno lambda dla wszystkich stref, skalibrowane na przejściu config.LOOT_CALIBRATION_CROSSING (jedyne z liczbą w źródle):
    lambda rozwiązuje  sum_h w_h * (1 - exp(-lambda * L_h)) = p,  gdzie L_h to długość planowej trasy z tego przejścia do hubu h
    we WSZYSTKICH strefach (trasa może przecinać kilka stref), a w_h udział hubu. routes: trasy bazowe z network.compute_routes,
    shares: udziały hubów P(hub | przejście).
    """
    # środek strefy: przejście (albo własny punkt "center"), przypięte do najbliższego węzła grafu
    centers = network.snap_points(G, {name: z.get("center", config.CROSSINGS[z["crossing"]])
                                      for name, z in config.LOOT_ZONES.items()})
    zones_xy = {name: (G.nodes[n]["x"], G.nodes[n]["y"], config.LOOT_ZONES[name]["radius_km"] * 1000)
                for name, n in centers.items()}
    in_zone = _zone_edges(G, zones_xy)
    p = loot_share(month)

    c = config.LOOT_CALIBRATION_CROSSING
    legs = []   # (udział hubu, km planowej trasy w strefach)
    if c in shares.index:
        for h in shares.columns:
            w = float(shares.loc[c, h])
            r = routes.get((c, h))
            if w > 0 and r is not None and r["path"]:
                legs.append((w, sum(in_zone[e][1] for e in zip(r["path"][:-1], r["path"][1:]) if e in in_zone)))
    wsum = sum(w for w, _ in legs)
    legs = [(w / wsum, km) for w, km in legs if km > 0] if wsum > 0 else []
    if not legs:   # brak ruchu z przejścia kalibracji: typowa droga przez strefę to jej promień
        legs = [(1.0, config.LOOT_ZONES[next(iter(config.LOOT_ZONES))]["radius_km"])]
    L = sum(w * km for w, km in legs)
    lam = _solve_lambda(legs, p)
    hazard = {e: lam * km for e, (_, km) in in_zone.items()}

    if not quiet:
        print(f"Grabieże ({month}): p = {p:.0%} na planowej trasie z {c}"
              + ("" if month in config.LOOT_SHARE_BY_MONTH else " (ZAŁOŻENIE: brak danych dla tego miesiąca)")
              + f"; planowo {L:.1f} km w strefach, ryzyko {lam:.3f} na km")
        for name, z in config.LOOT_ZONES.items():
            n = sum(1 for zn, _ in in_zone.values() if zn == name)
            print(f"  strefa {name}: promień {z['radius_km']:g} km, {n} krawędzi")
    return hazard


def _solve_lambda(legs, p):
    """lambda, przy którym średni udział obrabowanych sum w * (1 - exp(-lambda * km)) = p (bisekcja).
    Udziały tras bez strefy (km = 0) są już pominięte, więc p jest liczone wśród tras przez strefy."""
    if p <= 0:
        return 0.0
    if p >= sum(w for w, _ in legs):
        raise ValueError(f"Udział grabieży p = {p} jest nieosiągalny dla tras z przejścia kalibracji")

    def share(lam):
        return sum(w * (1 - math.exp(-lam * km)) for w, km in legs)
    lo, hi = 0.0, 1.0
    while share(hi) < p:
        hi *= 2
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if share(mid) < p else (lo, mid)
    return (lo + hi) / 2


def draws(n, seed):
    """Losowania z góry dla n ciężarówek: próg E ~ Exp(1), ułamek utraconego ładunku i czas postoju [min]."""
    rng = np.random.default_rng([seed, 13])
    return (rng.exponential(1.0, n),
            rng.uniform(*config.LOOT_FRACTION, n),
            rng.uniform(*config.LOOT_DELAY_MIN, n))


class ConvoyGate:
    """Zbieranie konwojów na wyjeździe z przejścia: odjazd przy CONVOY_SIZE ciężarówkach albo po CONVOY_MAX_WAIT_MIN."""

    def __init__(self, env, size=None, max_wait=None):
        self.env = env
        self.size = size or config.CONVOY_SIZE
        self.max_wait = config.CONVOY_MAX_WAIT_MIN if max_wait is None else max_wait
        self.groups = {}   # przejście -> {"waiting": [zdarzenia], "batch": numer}

    def join(self, crossing):
        g = self.groups.setdefault(crossing, {"waiting": [], "batch": 0})
        ev = self.env.event()
        g["waiting"].append(ev)
        if len(g["waiting"]) >= self.size:
            self._release(g)
        elif len(g["waiting"]) == 1:
            self.env.process(self._timer(g, g["batch"]))
        return ev

    def _release(self, g):
        for ev in g["waiting"]:
            ev.succeed()
        g["waiting"] = []
        g["batch"] += 1

    def _timer(self, g, batch):
        yield self.env.timeout(self.max_wait)
        if g["batch"] == batch and g["waiting"]:
            self._release(g)
