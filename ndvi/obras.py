"""Avanço das áreas de trabalho (abertura / preparo de solo) a partir do NDVI.

Regras, pixel a pixel (10 m), só em imagens com a fazenda quase sem nuvem (>= min_limpo):
  * "trabalhado" (acumulado desde `inicio`) vale por qualquer um dos dois caminhos:
      a) o pixel apareceu como solo exposto (0 <= NDVI < limiar_solo, 0,35) e NÃO estava exposto nos 180 dias
         antes do início (estradas, currais e aguadas que já eram solo ficam de fora);
      b) o pixel ficou abaixo de limiar_trabalho (0,70) em DUAS leituras seguidas dele sem nuvem (em imagens com pelo
         menos 60% da fazenda limpa; o pixel com nuvem não conta), em manchas de pelo menos
         3 × 3 pixels (tira estradas e aceiros finos), e não era baixo na maioria das imagens dos 180 dias antes do
         início (mata rala, aguada, beira de estrada). É o que pega a área gradeada que já rebrotou um pouco (NDVI
         0,3–0,6), que nunca chega a solo nu numa imagem limpa. Duas imagens seguidas evitam contar uma imagem com
         fumaça ou névoa (como a de 19/10/2026 em La Esperanza, que baixou o NDVI da fazenda inteira).
    O pasto intocado em La Esperanza fica em 0,85–0,92 nos meses de chuva e 0,80–0,84 no inverno.
  * "baixo agora": NDVI < limiar_trabalho na data (mesmas manchas de 3 × 3);
  * "verde de novo": já trabalhado e com NDVI >= limiar_verde (0,75) na data (forrageira fechando).
O estado fica em docs/img/_estado/<fazenda>_obras.npz.
"""
import json, datetime as dt
import numpy as np
from rasterio.features import rasterize
from shapely.geometry import shape

def _ord(day): return dt.date.fromisoformat(day).toordinal()

def _abre(m):
    """abertura morfológica 3 × 3 (erosão e dilatação): some com o que tem menos de 3 pixels de largura"""
    def viz(a, f):
        p = np.pad(a, 1, constant_values=(f == np.logical_and))
        out = p[1:-1, 1:-1].copy()
        for dy in (0, 1, 2):
            for dx in (0, 1, 2):
                out = f(out, p[dy:dy + a.shape[0], dx:dx + a.shape[1]])
        return out
    return viz(viz(m, np.logical_and), np.logical_or)

class Obras:
    def __init__(self, root, docs, key, cfg, T, H, W):
        self.cfg = cfg; self.key = key
        gj = json.loads((root / cfg['geojson']).read_text(encoding='utf-8'))
        self.gj = gj
        self.units = [f['properties'] for f in gj['features']]
        self.ids = rasterize([(shape(f['geometry']), i + 1) for i, f in enumerate(gj['features'])],
                             out_shape=(H, W), transform=T, fill=0, dtype='int32')
        self.n = len(self.units)
        self.grupo = np.array([0] + [sorted({u['area'] for u in self.units}).index(u['area']) + 1 for u in self.units])
        self.areas = sorted({u['area'] for u in self.units})
        self.f = docs / 'img' / '_estado' / f'{key}_obras.npz'
        self.f.parent.mkdir(parents=True, exist_ok=True)
        z = np.load(self.f) if self.f.exists() else {}
        zero = lambda dtp: np.zeros((H, W), dtp)
        self.first = z['first'] if 'first' in z else zero('int32')          # 1ª data como solo exposto
        self.base = z['base'] if 'base' in z else zero(bool)                 # já era solo antes do início
        self.first_b = z['first_b'] if 'first_b' in z else zero('int32')    # 1ª data de NDVI baixo em 2 imagens seguidas
        self.prev_b = z['prev_b'] if 'prev_b' in z else zero(bool)          # baixo na última leitura sem nuvem do pixel
        self.prev_d = z['prev_d'] if 'prev_d' in z else zero('int32')       # data dessa leitura
        self.pre_n = z['pre_n'] if 'pre_n' in z else zero('int16')          # imagens limpas antes do início
        self.pre_b = z['pre_b'] if 'pre_b' in z else zero('int16')          # ... em que o pixel já era baixo
        self.inicio = _ord(cfg['inicio'])
        self.ls = cfg.get('limiar_solo', 0.35); self.lt = cfg.get('limiar_trabalho', 0.70)
        self.lv = cfg.get('limiar_verde', 0.75)
        self.min_limpo = cfg.get('min_limpo', 0.9)

    def _trab(self, o):
        base_b = (self.pre_n > 0) & (self.pre_b * 2 >= self.pre_n)
        return (((self.first > 0) & (self.first <= o) & ~self.base) |
                ((self.first_b > 0) & (self.first_b <= o) & ~base_b))

    def update(self, day, nd, limpo, D):
        """nd: NDVI com -9 onde inválido (nuvem/sem dado)"""
        valid = (nd > -1.5) & (self.ids > 0)
        bare = valid & (nd >= 0) & (nd < self.ls)
        baixo = _abre(valid & (nd < self.lt)) & valid
        o = _ord(day)
        if limpo >= self.min_limpo:
            if o < self.inicio:
                if o >= self.inicio - 180:
                    self.base |= bare
                    self.pre_n += valid.astype('int16'); self.pre_b += baixo.astype('int16')
            else:   # guarda a data MAIS ANTIGA em que o pixel apareceu exposto (vale em qualquer ordem de processamento)
                new = bare & ((self.first == 0) | (self.first > o))
                self.first[new] = o
        if limpo >= 0.6:
            # NDVI baixo nesta leitura e na leitura anterior do mesmo pixel sem nuvem: trabalhado desde a anterior
            seg = valid & (self.prev_d < o)          # só em ordem de data (o backfill e o robô vão do mais antigo ao mais novo)
            if o >= self.inicio:
                dois = seg & baixo & self.prev_b & (self.prev_d > 0)
                d0 = np.maximum(self.prev_d, self.inicio)
                novo = dois & ((self.first_b == 0) | (self.first_b > d0))
                self.first_b[novo] = d0[novo]
            self.prev_b = np.where(seg, baixo, self.prev_b); self.prev_d = np.where(seg, o, self.prev_d)
        if o < self.inicio - 60 or limpo < 0.6:
            return
        trab = self._trab(o)
        green = trab & valid & (nd >= self.lv)
        S = D.setdefault('obras', {'inicio': self.cfg['inicio'], 'unidades': self.units, 'areas': self.areas, 'serie': {}})
        S['unidades'] = self.units; S['areas'] = self.areas; S['inicio'] = self.cfg['inicio']
        S['limiares'] = {'solo': self.ls, 'trabalho': self.lt, 'verde': self.lv}
        def put(key, sel_tot):
            tot = sel_tot.sum()
            if tot == 0: return
            v = (sel_tot & valid).sum()
            row = [day, round(100 * (sel_tot & trab).sum() / tot, 1),
                   round(100 * (sel_tot & baixo).sum() / max(v, 1), 1) if v / tot >= 0.6 else None,
                   round(100 * (sel_tot & green).sum() / tot, 1), round(v / tot, 2)]
            ser = S['serie'].setdefault(key, [])
            ser[:] = [r for r in ser if r[0] != day] + [row]; ser.sort(key=lambda r: r[0])
        for i, u in enumerate(self.units, start=1):
            put(u['id'], self.ids == i)
        for gi, a in enumerate(self.areas, start=1):
            put(a, self.grupo[self.ids] == gi)
        put('_total', self.ids > 0)

    def recalcula(self, D):
        """refaz a coluna 'trabalhado' de todas as datas com o estado final (uma imagem processada depois
        pode ter revelado solo exposto numa data anterior)"""
        S = D.get('obras')
        if not S: return
        dias = sorted({r[0] for ser in S['serie'].values() for r in ser})
        grp = self.grupo[self.ids]
        tot_u = np.bincount(self.ids.ravel(), minlength=self.n + 1)
        tot_g = np.bincount(grp.ravel(), minlength=len(self.areas) + 1)
        tot_t = (self.ids > 0).sum()
        for d in dias:
            t = self._trab(_ord(d)) & (self.ids > 0)
            cu = np.bincount(self.ids[t], minlength=self.n + 1); cg = np.bincount(grp[t], minlength=len(self.areas) + 1)
            val = {u['id']: 100 * cu[i] / tot_u[i] for i, u in enumerate(self.units, start=1) if tot_u[i]}
            val.update({a: 100 * cg[i] / tot_g[i] for i, a in enumerate(self.areas, start=1) if tot_g[i]})
            val['_total'] = 100 * t.sum() / tot_t
            for k, ser in S['serie'].items():
                for r in ser:
                    if r[0] == d and k in val: r[1] = round(float(val[k]), 1)

    def save(self):
        np.savez_compressed(self.f, first=self.first, base=self.base, first_b=self.first_b, prev_b=self.prev_b,
                            prev_d=self.prev_d, pre_n=self.pre_n, pre_b=self.pre_b)
