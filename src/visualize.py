"""visualize.py – animacja przebiegu NASZEGO modelu (sim.py): kolejki na przejściach, ciężarówki na drogach, zniszczenia,
objazdy D* Lite i (z --demand) zapasy hubów.

Najpierw liczy się zwykła symulacja run.run_once z rejestratorem (Recorder), potem animacja odtwarza nagranie.
Flagi symulacji są te same co w run.py (--month, --seed, --m2, --scenario, --block-main, --no-debris ...), dochodzą tylko
flagi animacji (--start-day, --days, --step, --fps, --tracer, --out). Wynik animacji = wynik run.py z tymi samymi flagami.

Uruchomienie (z katalogu głównego projektu, tak jak run.py):
    python src/visualize.py --month 2024-03
    python src/visualize.py --month 2024-03 --m2 --start-day 5 --days 2
    python src/visualize.py --month 2024-03 --block-main "5 08:00" --start-day 5 --days 1 --step 5
    python src/visualize.py --month 2024-10 --looting --start-day 8 --start-hour 7 --days 0.5 --step 5

W Colabie:
    !python src/visualize.py --month 2024-03 --days 2
    from IPython.display import Video; Video('output/2024-03/animacja.mp4', embed=True)

Co widać:
  * drogi pokolorowane wg zniszczeń (szary = brak, żółty -> ciemnoczerwony = coraz gorzej), czarne = zablokowane,
  * przejścia (kwadraty): wielkość = kolejka, podpis "kolejka / odprawa zajęte/stanowiska"; czerwony krzyżyk = zamknięte,
  * ciężarówki w drodze: zielona = jedzie swobodnie, czerwona = mocno zwolniona (zniszczenia), fioletowa = stoi bez drogi,
    czarna = właśnie rabowana (--looting); przerywane okręgi to strefy ryzyka grabieży,
  * huby (trójkąty): z --demand kolor = uproszczona faza (1 zielony ... 5 bordowy) i zapas żywności,
  * ciężarówka-tracer (duża, z czarną obwódką): szara przerywana = trasa z 1. dnia miesiąca, granatowa = przejechane,
    niebieska = aktualny plan D* Lite. Licznik objazdów to ten sam licznik co kolumna replans w truck_log.csv.
Ciężarówki jadą po liniach prostych między węzłami (nie po geometrii krawędzi); tło rysuje pełną geometrię.
"""
import shutil
from bisect import bisect_right
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.animation import FuncAnimation, FFMpegWriter, PillowWriter
from matplotlib.collections import LineCollection

import config
import run
from fsm import S

DMG_MAX = 12.0                     # powyżej tego kolor drogi się nie zmienia
ROAD = {S.DRIVE, S.STUCK, S.LOOTED}
PHASE_COL = {1: "#2e9e44", 2: "#c8d63a", 3: "#f5a623", 4: "#e2541b", 5: "#7a0c0c"}


class Recorder:
    """Nagrywa przebieg sim.run_simulation (sim woła metody w trakcie). Nic nie losuje, nie zmienia wyników."""

    def __init__(self):
        self.trucks = {}        # id -> (przejście, hub, fsm); fsm.history uzupełnia się w trakcie symulacji
        self.moves = {}         # id -> lista (t0, t1, u, v, spowolnienie)
        self.plans = {}         # id -> lista (t, [węzeł startu] + plan) albo (t, None) gdy brak drogi
        self.events = []        # (minuta, etykieta, {(u, v): (zniszczenia, zablokowana)} albo None, zamknięte przejścia)
        self.demand_snaps = []  # (minuta, snapshot DemandModel)

    def begin(self, G, crossing_nodes, hub_nodes, baseline_plan, lanes):
        self.G, self.crossing_nodes, self.hub_nodes = G, crossing_nodes, hub_nodes
        self.baseline = baseline_plan
        self.lanes = {c: r.capacity for c, r in lanes.items()}
        self.edge0 = {(u, v): self._edge_state(G, u, v) for u, v in G.edges()}   # stan dróg przed zdarzeniami
        self.speed = config.TRUCK_SPEED_KMH * 1000 / 60   # m/min

    @staticmethod
    def _edge_state(G, u, v):
        ds = G[u][v].values()
        return max(d.get("damage", 0) for d in ds), any(d.get("blocked", 0) > 0 for d in ds)

    def truck(self, row, fsm):
        self.trucks[row.truck_id] = (row.crossing, row.hub, fsm)

    def plan(self, tid, now, node, plan):
        self.plans.setdefault(tid, []).append((now, None if plan is None else [node] + list(plan)))

    def move(self, tid, now, dt, u, v):
        d = min(self.G[u][v].values(), key=lambda e: e["time_min"])
        free = d["length"] / (self.speed * d.get("speed_factor", 1.0))
        self.moves.setdefault(tid, []).append((now, now + dt, u, v, dt / free if free > 0 else 1.0))

    def event(self, now, label, changed, G, closed):
        diff = None if changed is None else {(u, v): self._edge_state(G, u, v) for u, v in changed if G.has_edge(u, v)}
        self.events.append((now, label, diff, frozenset(closed) if closed else frozenset()))

    def demand(self, now, snap):
        self.demand_snaps.append((now, snap))


class Player:
    """Odtwarza nagranie: jedna klatka = stan modelu w chwili t."""

    def __init__(self, rec, log, a, month_start):
        self.rec, self.a, self.month_start = rec, a, month_start
        self.G = rec.G
        self.t0 = (a.start_day - 1) * 1440 + a.start_hour * 60
        self.t1 = self.t0 + a.days * 1440
        self.replans = log.set_index("truck_id")["replans"].to_dict()

        # tylko ciężarówki obecne w oknie animacji
        self.items = []
        for tid, (crossing, hub, fsm) in rec.trucks.items():
            times = [h[1] for h in fsm.history]
            states = [h[0] for h in fsm.history]
            end = times[-1] if states[-1] in (S.DONE, S.GAVE_UP, S.REJECTED) else np.inf
            if times[0] > self.t1:
                continue
            mv = rec.moves.get(tid, [])
            self.items.append(dict(id=tid, crossing=crossing, hub=hub, times=times, states=states, end=end,
                                   moves=mv, mt0=[m[0] for m in mv]))
        self.tracer = None
        self.fixed_tracer = a.tracer is not None
        self.ev_i = 0
        self.closed = frozenset()
        self.log_lines = []
        self.demand_i = -1
        self._build_figure()

    # ------------------------------------------------------------------ wybór tracera
    def _pick_tracer(self, t):
        """--tracer ID albo (domyślnie) ciężarówka, która jest w drodze w chwili t: najpierw ta z objazdami,
        potem ta, której zostało najwięcej jazdy. Po dojechaniu tracera wybieramy następnego."""
        if self.fixed_tracer:
            hit = [it for it in self.items if it["id"] == self.a.tracer]
            if not hit:
                raise SystemExit(f"Ciężarówka {self.a.tracer} nie pojawia się w oknie animacji.")
            return hit[0]
        best, key = None, None
        for it in self.items:
            if it["times"][0] > t or not it["moves"] or not (it["moves"][0][0] <= t < it["moves"][-1][1]):
                continue
            k = (self.replans.get(it["id"], 0) > 0, it["moves"][-1][1] - t)
            if key is None or k > key:
                best, key = it, k
        return best

    def _set_tracer(self, it):
        self.tracer = it
        base = self.rec.baseline.get((it["crossing"], it["hub"])) if it else None
        if base:
            start = self.rec.crossing_nodes[it["crossing"]]
            self.base_line.set_data(*zip(*[self._xy(n) for n in [start] + base]))
        else:
            self.base_line.set_data([], [])

    # ------------------------------------------------------------------ rysunek
    def _xy(self, n):
        d = self.G.nodes[n]
        return d["x"], d["y"]

    def _build_figure(self):
        self.pairs, segs, seen = [], [], {}
        for u, v, k, d in self.G.edges(keys=True, data=True):
            key = (min(u, v), max(u, v))
            if key in seen:
                continue
            seen[key] = len(self.pairs)
            self.pairs.append(key)
            geom = d.get("geometry")
            segs.append(np.array(geom.coords) if geom is not None else np.array([self._xy(u), self._xy(v)]))
        self.pair_idx = seen
        self.edge_state = dict(self.rec.edge0)
        self.cmap = plt.get_cmap("YlOrRd")
        self.colors = [self._pair_color(p) for p in self.pairs]

        self.fig, self.ax = plt.subplots(figsize=(9, 11.5), dpi=100)
        self.ax.set_axis_off()
        self.ax.set_aspect("equal")
        self.lc = LineCollection(segs)
        self.ax.add_collection(self.lc)
        self.ax.autoscale()
        self._apply_colors()

        self.base_line, = self.ax.plot([], [], color="#555555", lw=2, ls="--", zorder=5,
                                       label="tracer: trasa z 1. dnia miesiąca")
        self.done_line, = self.ax.plot([], [], color="#0b1f66", lw=2.6, zorder=6, label="tracer: przejechane")
        self.plan_line, = self.ax.plot([], [], color="#3d8bff", lw=2.6, zorder=6, label="tracer: aktualny plan D* Lite")
        self.sc = self.ax.scatter([], [], s=28, zorder=8, edgecolors="black", linewidths=0.4)
        self.tr_sc = self.ax.scatter([], [], s=140, zorder=9, edgecolors="black", linewidths=1.6)

        # przejścia: tylko te z ruchem w miesiącu
        used = {it["crossing"] for it in self.items}
        self.cross = {c: n for c, n in self.rec.crossing_nodes.items() if c in used}
        cxy = np.array([self._xy(n) for n in self.cross.values()]) if self.cross else np.empty((0, 2))
        self.cross_sc = self.ax.scatter(cxy[:, 0], cxy[:, 1], marker="s", s=60, color="deepskyblue",
                                        edgecolor="black", zorder=10)
        self.closed_sc = self.ax.scatter([], [], marker="x", s=160, color="red", linewidths=3, zorder=11)
        self.cross_txt = {c: self.ax.annotate("", self._xy(n), fontsize=7.5, xytext=(9, -4), textcoords="offset points",
                                              zorder=12, bbox=dict(fc="white", alpha=0.8, ec="none", pad=1))
                          for c, n in self.cross.items()}

        hxy = np.array([self._xy(n) for n in self.rec.hub_nodes.values()])
        self.hub_sc = self.ax.scatter(hxy[:, 0], hxy[:, 1], marker="^", s=130, color="limegreen", edgecolor="black",
                                      zorder=10)
        self.hub_txt = {h: self.ax.annotate(h.replace("Hub_", ""), self._xy(n), fontsize=7.5, xytext=(7, 5),
                                            textcoords="offset points", zorder=12,
                                            bbox=dict(fc="white", alpha=0.8, ec="none", pad=1))
                        for h, n in self.rec.hub_nodes.items()}

        if self.a.looting:
            for name, z in config.LOOT_ZONES.items():
                n = self.rec.crossing_nodes.get(z["crossing"])
                if n is not None:
                    self.ax.add_patch(plt.Circle(self._xy(n), z["radius_km"] * 1000, fill=False, ls="--", lw=1.2,
                                                 ec="black", zorder=4))
            self.ax.plot([], [], ls="--", color="black", lw=1.2, label="strefa ryzyka grabieży")
        self.ax.legend(loc="lower right", bbox_to_anchor=(1.0, 0.03), fontsize=7.5)
        flags = [f for f, on in (("rozładunek", self.a.unloading), ("popyt", self.a.demand),
                                 ("zdarzenia losowe", self.a.stochastic), ("grabieże", self.a.looting),
                                 ("konwoje z eskortą", self.a.escort)) if on]
        sub = f"scenariusz {self.a.scenario}" if self.a.scenario else "model bazowy"
        if flags:
            sub += " + " + ", ".join(flags)
        self.ax.text(0.99, 0.005, f"{sub}, ziarno {self.a.seed}", transform=self.ax.transAxes, ha="right",
                     fontsize=7.5, color="#444")
        self.title = self.ax.set_title("", fontsize=12, weight="bold")
        self.info = self.ax.text(0.01, 0.99, "", transform=self.ax.transAxes, va="top", fontsize=7.5,
                                 family="monospace", bbox=dict(fc="white", alpha=0.88, ec="#999"))
        self.fig.tight_layout(rect=(0, 0, 1, 0.97))

    def _pair_color(self, pair):
        a, b = pair
        dmg, blocked = 0.0, False
        for e in ((a, b), (b, a)):
            st = self.edge_state.get(e)
            if st:
                dmg, blocked = max(dmg, st[0]), blocked or st[1]
        if blocked:
            return "black"
        if dmg <= 0:
            return "#d9d9d9"
        return self.cmap(0.25 + 0.75 * min(dmg / DMG_MAX, 1.0))

    def _apply_colors(self):
        self.lc.set_color(self.colors)
        self.lc.set_linewidths([2.4 if c == "black" else (0.5 if c == "#d9d9d9" else 1.3) for c in self.colors])

    # ------------------------------------------------------------------ stan w chwili t
    def _events_until(self, t):
        recolor = False
        while self.ev_i < len(self.rec.events) and self.rec.events[self.ev_i][0] <= t:
            minute, label, diff, closed = self.rec.events[self.ev_i]
            self.ev_i += 1
            self.closed = closed
            if diff:
                self.edge_state.update(diff)
                for u, v in diff:
                    i = self.pair_idx.get((min(u, v), max(u, v)))
                    if i is not None:
                        self.colors[i] = self._pair_color(self.pairs[i])
                recolor = True
            if label.startswith(("INCYDENT", "KONIEC INCYDENTU")):   # losowe incydenty: za dużo na log, liczymy je
                continue
            if minute >= self.t0 - 1440:   # do logu tylko zdarzenia z okolic okna
                stamp = (self.month_start + pd.Timedelta(minutes=minute)).strftime("%d.%m %H:%M")
                self.log_lines = (self.log_lines + [f"{stamp} {label[:70]}"])[-5:]
        if recolor:
            self._apply_colors()

    def _pos(self, it, t):
        """Położenie ciężarówki na drodze i spowolnienie bieżącego odcinka."""
        i = bisect_right(it["mt0"], t) - 1
        if i < 0:
            return self._xy(self.rec.crossing_nodes[it["crossing"]]), 1.0, None
        t0, t1, u, v, slow = it["moves"][i]
        if t >= t1:
            return self._xy(v), slow, v
        f = (t - t0) / (t1 - t0) if t1 > t0 else 1.0
        (x0, y0), (x1, y1) = self._xy(u), self._xy(v)
        return (x0 + (x1 - x0) * f, y0 + (y1 - y0) * f), slow, u

    @staticmethod
    def _truck_color(state, slow):
        if state == S.STUCK:
            return "#7b2d8b"
        if state == S.LOOTED:
            return "black"
        return plt.get_cmap("RdYlGn_r")(min(max((slow - 1) / 4, 0), 1))

    def update(self, frame):
        t = self.t0 + frame * self.a.step
        self._events_until(t)

        queue, service, returned, convoy = {}, {}, {}, {}
        unload = {}
        pts, cols = [], []
        n_road = n_stuck = n_slow = delivered = gave_up = n_looting = 0
        tr_state = None
        for it in self.items:
            if it["times"][0] > t:
                continue
            st = it["states"][bisect_right(it["times"], t) - 1]
            if st == S.DONE:
                delivered += 1
                continue
            if st in (S.GAVE_UP, S.REJECTED):
                gave_up += 1
                continue
            c = it["crossing"]
            if st in (S.ARRIVAL, S.QUEUE):
                queue[c] = queue.get(c, 0) + 1
            elif st == S.SERVICE:
                service[c] = service.get(c, 0) + 1
            elif st == S.RETURNED:
                returned[c] = returned.get(c, 0) + 1
            elif st == S.CONVOY:
                convoy[c] = convoy.get(c, 0) + 1
            elif st == S.UNLOAD:
                unload[it["hub"]] = unload.get(it["hub"], 0) + 1
            elif st in ROAD:
                xy, slow, _ = self._pos(it, t)
                n_road += 1
                n_stuck += st == S.STUCK
                n_looting += st == S.LOOTED
                n_slow += slow > 2
                pts.append(xy)
                cols.append(self._truck_color(st, slow))
        self.sc.set_offsets(np.array(pts) if pts else np.empty((0, 2)))
        self.sc.set_facecolors(cols if cols else "none")

        # przejścia
        sizes = []
        for c in self.cross:
            q = queue.get(c, 0)
            sizes.append(60 + 12 * q)
            txt = f"{c}\nkolejka {q} | odprawa {service.get(c, 0)}/{self.rec.lanes.get(c, '?')}"
            if returned.get(c):
                txt += f"\nzawrócone {returned[c]}"
            if convoy.get(c):
                txt += f"\nczeka na konwój {convoy[c]}"
            self.cross_txt[c].set_text(txt)
        self.cross_sc.set_sizes(sizes)
        cl = [self._xy(n) for c, n in self.cross.items() if c in self.closed]
        self.closed_sc.set_offsets(np.array(cl) if cl else np.empty((0, 2)))

        # huby (zapas i faza z ostatniej doby przed t)
        while self.demand_i + 1 < len(self.rec.demand_snaps) and self.rec.demand_snaps[self.demand_i + 1][0] <= t:
            self.demand_i += 1
        snap = self.rec.demand_snaps[self.demand_i][1] if self.demand_i >= 0 else None
        hub_cols = []
        for h in self.rec.hub_nodes:
            txt = h.replace("Hub_", "")
            if snap and h in snap:
                v = snap[h]
                txt += f"\nfaza {v['phase']}, zapas {v['stock_food_mt']:.0f} t"
                hub_cols.append(PHASE_COL.get(v["phase"], "limegreen"))
            else:
                hub_cols.append("limegreen")
            if unload.get(h):
                txt += f"\nrozładunek {unload[h]}"
            self.hub_txt[h].set_text(txt)
        self.hub_sc.set_facecolors(hub_cols)

        # tracer (domyślnie: po dojechaniu bierzemy następnego)
        if self.tracer is None or (not self.fixed_tracer and
                                   not (self.tracer["moves"] and self.tracer["moves"][0][0] <= t < self.tracer["moves"][-1][1])):
            nxt = self._pick_tracer(t)
            if nxt is not self.tracer and (nxt is not None or not self.fixed_tracer):
                self._set_tracer(nxt)
        tr_line = ""
        tr = self.tracer
        if tr and tr["times"][0] <= t:
            tr_state = tr["states"][bisect_right(tr["times"], t) - 1]
        if tr and tr_state in ROAD:
            xy, slow, at = self._pos(tr, t)
            self.tr_sc.set_offsets([xy])
            self.tr_sc.set_facecolors([self._truck_color(tr_state, slow)])
            driven = [m for m in tr["moves"] if m[0] <= t]
            if driven:   # przejechane: węzły od startu do ostatniego, ostatni punkt = bieżące położenie
                pts_done = [self._xy(driven[0][2])] + [self._xy(m[2]) for m in driven[1:]] + [xy]
                self.done_line.set_data(*zip(*pts_done))
            else:
                self.done_line.set_data([], [])
            plans = [p for p in self.rec.plans.get(tr["id"], []) if p[0] <= t]
            plan = plans[-1][1] if plans else None
            if plan:
                node = driven[-1][3] if driven else plan[0]   # węzeł, do którego jedzie (albo w którym stoi)
                rest = plan[plan.index(node):] if node in plan else plan
                self.plan_line.set_data(*zip(*([xy] + [self._xy(n) for n in rest])))
            else:
                self.plan_line.set_data([], [])
            tr_line = (f"\ntracer #{tr['id']}: {tr['crossing']} → {tr['hub']}, "
                       f"objazdy {max(len(plans) - 1, 0)}")
        else:
            self.tr_sc.set_offsets(np.empty((0, 2)))
            self.plan_line.set_data([], [])
            if tr is None:
                self.done_line.set_data([], [])
            else:
                st = tr["states"][bisect_right(tr["times"], t) - 1] if tr["times"][0] <= t else None
                if st == S.DONE:
                    tr_line = f"\ntracer #{tr['id']}: dowiózł do {tr['hub']} (objazdy {self.replans.get(tr['id'], 0)})"
                elif st is not None:
                    tr_line = f"\ntracer #{tr['id']}: {st.value} na {tr['crossing']}"

        when = self.month_start + pd.Timedelta(minutes=t)
        self.title.set_text(f"Symulacja {when:%d.%m.%Y %H:%M}")
        n_blocked = sum(1 for c in self.colors if c == "black")
        n_q = sum(queue.values())
        looted = sum(1 for it in self.items if S.LOOTED in it["states"]
                     and it["times"][it["states"].index(S.LOOTED)] <= t)
        loot_line = f"\nobrabowane od 1. dnia: {looted}   rabowane teraz: {n_looting}" if self.a.looting else ""
        self.info.set_text(f"w kolejkach: {n_q:4d}   w odprawie: {sum(service.values()):3d}\n"
                           f"na drogach: {n_road:4d}   zwolnione >2x: {n_slow:3d}   bez drogi: {n_stuck}\n"
                           f"dowiezione od 1. dnia: {delivered}   nie dowiezione: {gave_up}\n"
                           f"zamknięte odcinki dróg: {n_blocked}" + loot_line
                           + tr_line + ("\n" + "\n".join(self.log_lines) if self.log_lines else ""))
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
        return out


def main():
    p = run.make_parser()
    g = p.add_argument_group("animacja")
    g.add_argument("--start-day", type=int, default=1, help="dzień miesiąca, od którego zaczyna się animacja")
    g.add_argument("--start-hour", type=float, default=0,
                   help="godzina startu animacji (ciężarówki wjeżdżają w config.OPEN_HOURS, przy małym ruchu noc jest pusta)")
    g.add_argument("--days", type=float, default=2, help="ile dób pokazać (0.5 = 12 h)")
    g.add_argument("--step", type=float, default=15, help="minuty symulacji na klatkę")
    g.add_argument("--fps", type=int, default=12)
    g.add_argument("--tracer", type=int, default=None,
                   help="id ciężarówki do śledzenia (domyślnie wybór automatyczny: ciężarówka w drodze, najpierw z objazdem)")
    g.add_argument("--out", default=None)
    a = p.parse_args()
    run.apply_flags(a)
    double_trucks = run.apply_scenario(a) if a.scenario else False

    rec = Recorder()
    print("Liczę symulację (tę samą co run.py z tymi flagami)...")
    log, *_ = run.run_once(a, a.seed, double_trucks, recorder=rec)
    print(f"Ciężarówek w miesiącu: {len(log)}, dowiezionych: {int(log['delivered'].sum())}")

    month_start = pd.Timestamp(f"{a.month}-01")
    player = Player(rec, log, a, month_start)
    print(f"Ciężarówek z objazdem w miesiącu: {int((log['replans'] > 0).sum())}")
    out = a.out or config.OUTPUT / a.month / (f"scenario_{a.scenario}" if a.scenario else "") / "animacja.mp4"
    player.render(out)


if __name__ == "__main__":
    main()
