"""Standalone NumPy inference for the two-seed route/platform spacing model.

Pass fresh, completed five-minute snapshots only. Missing nodes or times stay
missing. A zero-second gap is valid. This performs no fitting or network I/O.
"""
from __future__ import annotations
from datetime import datetime
from zoneinfo import ZoneInfo
import numpy as np

_ZONE = ZoneInfo("America/New_York")
_OFFSETS = np.array([0, 900-86400, 1800-86400],np.int64)
_HISTORY = np.arange(-7,1,dtype=np.int64)*300


def _sigmoid(x):
    return 1.0/(1.0+np.exp(-np.clip(x,-80,80)))


def _forward(inputs, weights):
    """The same affine taps, gates, graph supports and layer norms as training."""
    def linear(z, name):
        return z @ weights[name + ".weight"].T + weights[name + ".bias"]

    x = linear(inputs,"project")
    total = 0
    for i,step in enumerate((1,2,4)):
        taps = np.concatenate((x[:,:-step], x[:,step:]),axis=-1)
        a,b = np.split(linear(taps,f"block.gates.{i}.affine"),2,axis=-1)
        z = np.tanh(a)*_sigmoid(b)
        merged = np.concatenate((z, weights['block.out_walk']@z, weights['block.in_walk']@z,
                                 weights["adaptive"]@z),axis=-1)
        r = x[:,step:] + linear(merged,f"block.mix.{i}")
        centered = r-r.mean(axis=-1,keepdims=True)
        scaled = centered / np.sqrt((centered*centered).mean(axis=-1,keepdims=True)+1e-5)
        x = scaled*weights[f"block.norm.{i}.weight"] + weights[f"block.norm.{i}.bias"]
        total += linear(x[:,-1],f"block.skip.{i}")
    hidden = linear(total,"readout.0")
    return linear(hidden*_sigmoid(hidden),"readout.2")


def _clock(t):
    local = datetime.fromtimestamp(int(t), _ZONE)
    minute = local.hour*60+local.minute
    daily = minute*(2*np.pi/1440)
    weekly = (local.weekday()+minute/1440)*(2*np.pi/7)
    return np.sin(daily),np.cos(daily),np.sin(weekly),np.cos(weekly)


class GapForecaster:
    """The caller decides freshness, validates the file digest and handles storage."""
    def __init__(self, weights):
        with np.load(weights,allow_pickle=False) as loaded:
            data=dict(loaded)
        if data["schema"].item()!="mta-spacing-wave-v1" or not np.array_equal(data["horizons"], [15,30]):
            raise ValueError("Unsupported model")
        self.node_id,self.route,self.station,self.direction=(data[k] for k in ("node_id","route","station","direction"))
        self.edge_index = data["edge_index"]
        self.horizons = [15,30]
        self.train_end=int(data["train_end"])
        self.calibration_end=int(data["calibration_end"])
        self._index={str(k):i for i,k in enumerate(self.node_id)}
        self.center=data["center"]
        self.radius=data["radius"]
        self._seeds=[{k[len(prefix):]:v for k,v in data.items() if k.startswith(prefix)}
                     for prefix in ("seed0.","seed1.")]
        n = len(self.node_id)
        if n!=len(self._index) or self.center.shape!=(n,) or self.radius.shape!=(4,n,2):
            raise ValueError("Invalid node or calibration shape")
        if not all(np.isfinite(v).all() for v in data.values() if v.dtype.kind=="f"):
            raise ValueError("Nonfinite parameters")
        if np.any(self.radius<0):
            raise ValueError("Negative interval radius")

    @staticmethod
    def required_times(origin: int) -> list[int]:
        if not isinstance(origin,(int,np.integer)) or int(origin)%300:
            raise ValueError("Expected a completed UTC five-minute boundary")
        return np.unique(int(origin)+_HISTORY[:,None]+_OFFSETS).tolist()

    def _design(self,origin,snapshots):
        times=self.required_times(origin)
        if int(origin)<self.calibration_end:
            raise ValueError("Origin predates the end of calibration")
        columns=np.full((len(times),len(self.node_id)),np.nan,np.float32)
        for row,stamp in enumerate(times):
            for key,value in (snapshots.get(stamp) or {}).items():
                col=self._index.get(key)
                if col is None or value is None:
                    continue
                gap=float(value)
                if np.isnan(gap):
                    continue
                if not 0<=gap<=3600:
                    raise ValueError("Invalid gap seconds")
                columns[row,col]=gap
        selected=np.searchsorted(times,int(origin)+_HISTORY[:,None]+_OFFSETS)
        values=columns[selected].transpose(0,2,1)
        design=np.empty((8,len(self.node_id),11),np.float32)
        design[:,:,0:6:2]=np.nan_to_num((values-self.center[None,:,None])/300.,nan=0.)
        design[:,:,1:6:2]=np.isfinite(values)
        design[:,:,6:10]=np.asarray([_clock(t) for t in int(origin)+_HISTORY],dtype=np.float32)[:,None,:]
        design[:,:,10]=self.center/300.
        return design,values[-1]

    def _ensemble(self, x):
        return np.mean(np.stack([np.clip(_forward(x,w)*300.+self.center[None,:,None],0,3600)
                                 for w in self._seeds]),axis=0)

    def predict(self, origin: int, snapshots: dict) -> dict:
        """Return NumPy seconds. A missing origin yields NaNs for that node."""
        design,values=self._design(origin,snapshots)
        pred=self._ensemble(design[None])[0]
        current=values[:,0]
        known=np.isfinite(current)
        pred[~known]=np.nan
        if not np.isfinite(pred[known]).all():
            raise ValueError("Nonfinite forecast")
        band=datetime.fromtimestamp(int(origin),_ZONE).hour//6
        radius=self.radius[band]
        previous=values[:,1:]
        available=np.isfinite(previous)
        daily=np.where(available,previous,current[:,None])
        daily[~known]=np.nan
        return dict(current=current,prediction=pred,lower=np.maximum(0,pred-radius),
                    upper=np.minimum(3600,pred+radius),daily=daily,daily_available=available)

    def rows(self, origin: int, snapshots: dict) -> list[dict]:
        """JSON-ready records for observed platform/origin pairs only."""
        result=self.predict(origin,snapshots)
        return [dict(node_id=str(self.node_id[i]),route=str(self.route[i]),station=str(self.station[i]),
                     direction=str(self.direction[i]),origin_ts=int(origin),target_ts=int(origin)+60*h,
                     horizon_minutes=h,current=float(result['current'][i]),
                     prediction=float(result["prediction"][i,j]), lower=float(result["lower"][i,j]),
                     upper=float(result["upper"][i,j]),daily=float(result["daily"][i,j]),
                     daily_available=bool(result["daily_available"][i,j]))
                for i in np.flatnonzero(np.isfinite(result["current"])) for j,h in enumerate(self.horizons)]
