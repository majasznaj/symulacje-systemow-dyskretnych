"""Maszyna stanów ciężarówki (FSM). Każda ciężarówka jest zawsze w jednym stanie, a przejścia są z góry dozwolone.

    wjazd -> kolejka -> odprawa -> jazda <-> bez_drogi
    wjazd -> zawrócona -> wjazd (po REJECT_RETRY_H)  albo  zawrócona -> odrzucona   (system pełny, patrz config.CAPACITY_K)
                                   jazda -> rozładunek -> dowiozła   (rozładunek tylko z --unloading)
                                   jazda -> dowiozła                 (bez rozładunku)
                                   bez_drogi -> zrezygnowała
                                   jazda -> grabież -> jazda          (tylko z --looting)
               odprawa -> konwój -> jazda                             (tylko z --escort: czekanie na zebranie konwoju)

Stan 'odprawa' oddaje kontrolę do DES (stanowiska na przejściu, zasób SimPy), 'jazda' do routera D* Lite,
'rozładunek' do doków w hubie (zasób SimPy). Później dojdzie stan 'kryzys' (Utility AI).
Nieprawidłowe przejście zgłasza błąd, więc pomyłka w logice wychodzi od razu, a nie jako dziwny wynik.
"""
from enum import Enum


class S(str, Enum):
    ARRIVAL = "wjazd"
    QUEUE = "kolejka"
    SERVICE = "odprawa"
    DRIVE = "jazda"
    UNLOAD = "rozładunek"
    STUCK = "bez_drogi"
    DONE = "dowiozła"
    GAVE_UP = "zrezygnowała"
    RETURNED = "zawrócona"      # pojemność K przejścia wyczerpana, ciężarówka wróci po dobie
    REJECTED = "odrzucona"      # po MAX_ATTEMPTS odmowach
    LOOTED = "grabież"          # ciężarówka zatrzymana i obrabowana w drodze (--looting), potem jedzie dalej z resztą ładunku
    CONVOY = "konwój"           # czeka po odprawie na zebranie konwoju z eskortą (--escort)


ALLOWED = {
    S.ARRIVAL: {S.QUEUE, S.RETURNED},
    S.RETURNED: {S.ARRIVAL, S.REJECTED},
    S.QUEUE: {S.SERVICE},
    S.SERVICE: {S.DRIVE, S.CONVOY},
    S.CONVOY: {S.DRIVE},
    S.DRIVE: {S.STUCK, S.UNLOAD, S.DONE, S.LOOTED},   # DONE bezpośrednio, gdy rozładunek jest wyłączony
    S.LOOTED: {S.DRIVE},
    S.UNLOAD: {S.DONE},
    S.STUCK: {S.DRIVE, S.GAVE_UP},
    S.DONE: set(),
    S.GAVE_UP: set(),
    S.REJECTED: set(),
}
FINAL = {S.DONE, S.GAVE_UP, S.REJECTED}


class TruckFSM:
    def __init__(self, truck_id, now):
        self.truck_id = truck_id
        self.state = S.ARRIVAL
        self.history = [(S.ARRIVAL, now)]   # (stan, moment wejścia)

    def go(self, new, now):
        if new not in ALLOWED[self.state]:
            raise RuntimeError(f"ciężarówka #{self.truck_id}: niedozwolone przejście {self.state.value} -> {new.value}")
        self.state = new
        self.history.append((new, now))

    def minutes_in(self, state, now):
        """Łączny czas spędzony w danym stanie (w tym trwający, do chwili now)."""
        total = 0.0
        for i, (s, t0) in enumerate(self.history):
            if s == state:
                t1 = self.history[i + 1][1] if i + 1 < len(self.history) else now
                total += t1 - t0
        return total
