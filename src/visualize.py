"""visualize.py – animacja grafu dróg: zniszczenia UNOSAT, blokada, zmiana trasy i zwalnianie ciężarówek.

Uruchomienie (z katalogu głównego projektu, tak jak run.py):
    python src/visualize.py --month 2024-03
    python src/visualize.py --month 2024-03 --crossing "Kerem Shalom" --hub Hub_North --days 10 --blockade-day 4
    python src/visualize.py --month 2024-03 --out output/anim.gif

W Colabie:
    !python src/visualize.py --month 2024-03 --days 6
    from IPython.display import Video; Video('output/2024-03/animacja.mp4', embed=True)

Co widać:
  * drogi pokolorowane wg zniszczeń (szary = brak, żółty -> ciemnoczerwony = coraz gorzej), czarne = zablokowane,
  * ciężarówki jako kropki: zielona = jedzie z pełną prędkością, czerwona = mocno zwolniona, fioletowa = stoi bez drogi,
  * ciężarówka-tracer (duża, z czarną obwódką): szara linia = trasa na nieuszkodzonej sieci,
    niebieska = jej aktualna trasa wg routera D* Lite (zmienia się, gdy pojawiają się zniszczenia i blokada),
  * fale UNOSAT i odgruzowanie wchodzą w dniu zdjęcia (events.unosat_wave_events),
  * opcjonalna blokada drogi leżącej na trasie tracera (--blockade-day).
Ciężarówki jadą po liniach prostych między węzłami (nie po geometrii krawędzi); tło rysuje pełną geometrię.
To wizualizacja routingu i zniszczeń; nie zastępuje sim.py (bez kolejek na przejściach, bez rozładunku).
"""
import argparse
import random
import shutil
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import networkx as nx
import numpy as np
import pandas as pd
from matplotlib.animation import FuncAnimation, FFMpegWriter, PillowWriter
from matplotlib.collections import LineCollection

import config
import damage
import events
import network
from router import FieldRouter

V_FREE = config.TRUCK_SPEED_KMH * 1000 / 60      # m/min
DMG_MAX = 12.0                                   # powyżej tego kolor się nie zmienia


class Truck:
    def __init__(self, tid, node, hub, goal, tracer=False):
        self.id, self.node, self.hub, self.goal, self.tracer = tid, node, hub, goal, tracer
        self.nxt = None
        self.left = self.total = 0.0
        self.slow = 1.0
        self.stuck = False
        self.prev_plan = None


class Viz:
    def __init__(self, args):
        self.a = args
        self.rng = random.Random(args.seed)
        self.month_start = pd.Timestamp(f"{args.month}-01", tz="UTC")
        next_start = self.month_start + pd.offsets.MonthBegin(1)

        print("Wczytuję graf i zniszczenia...")
        self.G = network.load_graph()
        damage.set_base_weights(self.G)
        gdf = damage.prepare_points(damage.load_unosat())
        self.dm = damage.DamageModel(self.G, damage.filter_as_of(gdf, self.month_start.tz_localize(None)))
        self.crossing_nodes = network.snap_points(self.G, config.CROSSINGS)
        self.hub_nodes = network.snap_points(self.G, config.HUBS)
        if args.crossing not in self.crossing_nodes:
            raise SystemExit(f"Nieznane przejście {args.crossing}. Dostępne: {list(self.crossing_nodes)}")
        if args.hub not in self.hub_nodes:
            raise SystemExit(f"Nieznany hub {args.hub}. Dostępne: {list(self.hub_nodes)}")
        self.start = self.crossing_nodes[args.crossing]
        self.router = FieldRouter(self.G, self.hub_nodes, self.start)

        # zdarzenia: fale UNOSAT + odgruzowanie (+ blokada drogi z trasy tracera)
        self.events = events.unosat_wave_events(self.dm, gdf, self.month_start, next_start)
        self.base_route = self._baseline(self.start, self.hub_nodes[args.hub])
        if args.blockade_day is not None:
            mid = self.base_route[int(len(self.base_route) * 0.4):][:2]
            self.events += events.blockade_events(self.G, args.blockade_day * 1440, args.blockade_hours,
                                                  [tuple(mid)], f"droga {mid[0]}-{mid[1]}")
        self.events = [e for e in self.events if e.minute <= args.days * 1440]
        self.events.sort(key=lambda e: e.minute)
        self.ev_i = 0
        self.log = []
        print(f"Zdarzeń w animacji: {len(self.events)}")

        # stan symulacji
        self.t = 0.0
        self.trucks, self.next_id, self.next_spawn = [], 0, 0.0
        self.tracer = None
        self.reroutes = 0
        self.delivered = 0
        self.last_frame = -1
        self._build_figure()

    # ------------------------------------------------------------------ trasa bazowa (bez zniszczeń)
    def _baseline(self, u, v):
        def w(a, b, dd):
            return min(e["length"] / (V_FREE * damage.speed_factor(e)) for e in dd.values())
        return nx.shortest_path(self.G, u, v, weight=w)

    # ------------------------------------------------------------------ rysunek
    def _xy(self, n):
        d = self.G.nodes[n]
        return d["x"], d["y"]

    def _build_figure(self):
        self.pairs, segs = [], []
        seen = {}
        for u, v, k, d in self.G.edges(keys=True, data=True):
            key = (min(u, v), max(u, v))
            if key in seen:
                continue
            seen[key] = len(self.pairs)
            self.pairs.append(key)
            geom = d.get("geometry")
            segs.append(np.array(geom.coords) if geom is not None else np.array([self._xy(u), self._xy(v)]))
        self.pair_idx = seen
        self.fig, self.ax = plt.subplots(figsize=(9, 11), dpi=100)
        self.ax.set_axis_off()
        self.ax.set_aspect("equal")
        self.lc = LineCollection(segs, linewidths=0.6)
        self.ax.add_collection(self.lc)
        self.ax.autoscale()
        self._recolor()

        self.base_line, = self.ax.plot(*zip(*[self._xy(n) for n in self.base_route]), color="#777777", lw=2,
                                       ls="--", zorder=5, label="trasa bez zniszczeń")
        self.cur_line, = self.ax.plot([], [], color="#1f4fd8", lw=2.8, zorder=6, label="aktualna trasa tracera")
        self.sc = self.ax.scatter([], [], s=22, zorder=8, edgecolors="none")
        self.tr_sc = self.ax.scatter([], [], s=130, zorder=9, edgecolors="black", linewidths=1.6)
        for name, n in self.hub_nodes.items():
            x, y = self._xy(n)
            self.ax.scatter([x], [y], marker="^", s=110, color="limegreen", edgecolor="black", zorder=7)
            self.ax.annotate(name.replace("Hub_", ""), (x, y), fontsize=8, xytext=(5, 5),
                             textcoords="offset points", zorder=11)
        for name, n in self.crossing_nodes.items():
            x, y = self._xy(n)
            self.ax.scatter([x], [y], marker="s", s=80, color="deepskyblue", edgecolor="black", zorder=7)
            self.ax.annotate(name, (x, y), fontsize=7, xytext=(5, -9), textcoords="offset points", zorder=11)
        self.ax.legend(loc="lower left", fontsize=8)
        self.title = self.ax.set_title("", fontsize=12, weight="bold")
        self.info = self.ax.text(0.01, 0.99, "", transform=self.ax.transAxes, va="top", fontsize=8,
                                 family="monospace", bbox=dict(fc="white", alpha=0.85, ec="#999"))
        self.fig.tight_layout()

    def _recolor(self):
        cmap = plt.get_cmap("YlOrRd")
        cols = []
        for (a, b) in self.pairs:
            dmg, blocked = 0.0, False
            for u, v in ((a, b), (b, a)):
                if self.G.has_edge(u, v):
                    for d in self.G[u][v].values():
                        dmg = max(dmg, d.get("damage", 0))
                        blocked |= d.get("blocked", 0) > 0
            if blocked:
                cols.append("black")
            elif dmg <= 0:
                cols.append("#d9d9d9")
            else:
                cols.append(cmap(0.25 + 0.75 * min(dmg / DMG_MAX, 1.0)))
        self.lc.set_color(cols)
        self.lc.set_linewidths([2.4 if c == "black" else (0.6 if c == "#d9d9d9" else 1.4) for c in cols])

    # ------------------------------------------------------------------ symulacja
    def _slow(self, u, v):
        d = self.router._best(u, v)
        return d["time_min"] / (d["length"] / (V_FREE * damage.speed_factor(d)))

    def _spawn(self):
        is_tr = self.tracer is None
        hub = self.a.hub if is_tr else self.rng.choice(list(self.hub_nodes))
        t = Truck(self.next_id, self.start, hub, self.hub_nodes[hub], tracer=is_tr)
        self.next_id += 1
        if is_tr:
            self.tracer = t
        self.trucks.append(t)

    def _apply_events(self):
        while self.ev_i < len(self.events) and self.events[self.ev_i].minute <= self.t:
            ev = self.events[self.ev_i]
            self.ev_i += 1
            changed = ev.apply(self.G, self.dm)
            if ev.roads and changed:
                self.router.update(changed)
            self._recolor()
            stamp = (self.month_start + pd.Timedelta(minutes=self.t)).strftime("%d.%m %H:%M")
            self.log.append(f"{stamp} {ev.label}")
            self.log = self.log[-5:]

    def _move(self, dt):
        for t in list(self.trucks):
            rem = dt
            while rem > 1e-9:
                if t.nxt is None:
                    if t.node == t.goal:
                        self.trucks.remove(t)
                        self.delivered += 1
                        if t is self.tracer:
                            self.tracer = None
                        break
                    plan = self.router.plan(t.hub, t.node)
                    if plan is None:
                        t.stuck = True
                        break
                    t.stuck = False
                    if t.tracer:
                        if t.prev_plan is not None and plan != t.prev_plan[1:]:
                            self.reroutes += 1
                            self.log.append(f"TRACER: zmiana trasy ({len(plan)} węzłów do hubu)")
                            self.log = self.log[-5:]
                        t.prev_plan = [t.node] + plan
                    t.nxt = plan[0]
                    tm, _ = self.router.edge(t.node, t.nxt)
                    t.total = t.left = max(tm, 1e-6)
                    t.slow = self._slow(t.node, t.nxt)
                use = min(rem, t.left)
                t.left -= use
                rem -= use
                if t.left <= 1e-9:
                    t.node, t.nxt = t.nxt, None

    def _pos(self, t):
        x0, y0 = self._xy(t.node)
        if t.nxt is None:
            return x0, y0
        x1, y1 = self._xy(t.nxt)
        f = 1 - t.left / t.total
        return x0 + (x1 - x0) * f, y0 + (y1 - y0) * f

    def _color(self, t):
        if t.stuck:
            return "#7b2d8b"
        return plt.get_cmap("RdYlGn_r")(min(max((t.slow - 1) / 4, 0), 1))

    def step_to(self, frame):
        if frame == self.last_frame:
            return
        self.last_frame = frame
        self.t += self.a.step
        while self.next_spawn <= self.t:
            self._spawn()
            self.next_spawn += self.a.spawn_every
        self._apply_events()
        self._move(self.a.step)

    def update(self, frame):
        self.step_to(frame)
        pts = [self._pos(t) for t in self.trucks if not t.tracer]
        cols = [self._color(t) for t in self.trucks if not t.tracer]
        self.sc.set_offsets(np.array(pts) if pts else np.empty((0, 2)))
        self.sc.set_facecolors(cols if cols else "none")
        if self.tracer:
            self.tr_sc.set_offsets([self._pos(self.tracer)])
            self.tr_sc.set_facecolors([self._color(self.tracer)])
            nodes = ([self.tracer.node] + ([self.tracer.nxt] if self.tracer.nxt else [])
                     + (self.router.plan(self.tracer.hub, self.tracer.nxt or self.tracer.node) or []))
            self.cur_line.set_data(*zip(*[self._xy(n) for n in nodes]))
        else:
            self.tr_sc.set_offsets(np.empty((0, 2)))
            self.cur_line.set_data([], [])
        when = self.month_start + pd.Timedelta(minutes=self.t)
        self.title.set_text(f"{when:%d.%m.%Y %H:%M}   {self.a.crossing} → {self.a.hub}")
        stuck = sum(t.stuck for t in self.trucks)
        slowed = sum(1 for t in self.trucks if t.slow > 2)
        self.info.set_text(f"na drodze: {len(self.trucks)}   dowiezione: {self.delivered}\n"
                           f"zwolnione >2x: {slowed}   bez drogi: {stuck}\n"
                           f"zmian trasy tracera: {self.reroutes}\n" + "\n".join(self.log))
        return []

    def render(self, out):
        n = int(self.a.days * 1440 / self.a.step)
        anim = FuncAnimation(self.fig, self.update, frames=n, interval=1000 / self.a.fps, blit=False)
        out = Path(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.suffix == ".mp4" and not shutil.which("ffmpeg"):
            out = out.with_suffix(".gif")
            print("Brak ffmpeg, zapisuję GIF.")
        writer = FFMpegWriter(fps=self.a.fps) if out.suffix == ".mp4" else PillowWriter(fps=self.a.fps)
        print(f"Renderuję {n} klatek -> {out}")
        anim.save(out, writer=writer)
        print("Gotowe:", out)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--month", default=config.MONTH)
    p.add_argument("--crossing", default="Kerem Shalom")
    p.add_argument("--hub", default=next(iter(config.HUBS)), help="hub docelowy tracera")
    p.add_argument("--days", type=float, default=8, help="ile dób symulacji w animacji")
    p.add_argument("--step", type=float, default=30, help="minuty symulacji na klatkę")
    p.add_argument("--spawn-every", type=float, default=40, help="co ile min nowa ciężarówka")
    p.add_argument("--fps", type=int, default=15)
    p.add_argument("--blockade-day", type=float, default=None, help="doba, w której blokujemy drogę z trasy tracera")
    p.add_argument("--blockade-hours", type=float, default=72)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--out", default=None)
    a = p.parse_args()
    out = a.out or str(config.OUTPUT_DIR / a.month / "animacja.mp4") if hasattr(config, "OUTPUT_DIR") \
        else (a.out or f"output/{a.month}/animacja.mp4")
    Viz(a).render(out)


if __name__ == "__main__":
    main()