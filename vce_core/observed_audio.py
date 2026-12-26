"""Incremental source-bound observed intervals on one presentation clock.

Use decoded frame times, not compensated PCM values, as evidence. Storage
scales with real gaps/uncertain separations, not continuous decoded frames.
"""
from fractions import Fraction


def _fraction(value):
    if isinstance(value,bool):
        raise ValueError("Invalid source clock coordinate")
    return Fraction(str(value))


class ObservedAudioMap:
    def __init__(self, source_tick):
        """source_tick is the measured source stream timestamp precision."""
        self.source_tick=_fraction(source_tick)
        if self.source_tick<=0:
            raise ValueError("Unknown source timestamp precision")
        self._observed=[]
        self._missing=[]
        self._uncertain=[]
        self._overlap_uncertain=[]
        self._previous_start=None
        self._endpoint_precision=None

    @property
    def observed(self):
        return tuple(self._observed)

    @property
    def missing(self):
        return tuple(self._missing)

    @property
    def uncertain(self):
        return tuple(self._uncertain)

    @property
    def overlap_uncertain(self):
        return tuple(self._overlap_uncertain)

    @property
    def measured_end(self):
        return self._observed[-1][1] if self._observed else None

    @property
    def endpoint_precision(self):
        return self._endpoint_precision

    def add(self,start,count,rate):
        """Add one actual decoded frame relative to verified container origin.

        The declared presentation window begins at 0. Observed pre-roll
        before that origin is outside the presentation window, not invented
        silence. Only its positive overlap can be used for source support.
        """
        start=_fraction(start)
        if (type(count) is not int or type(rate) is not int or
                count<=0 or rate<=0 or
                (self._previous_start is not None and start<self._previous_start)):
            raise ValueError("Unverified decoded audio interval")
        self._previous_start=start
        # Decoded asettb=1/sr rounds into sample ticks in addition to the
        # original stream precision. Do not claim tiny differences as gaps.
        precision=self.source_tick+Fraction(1,rate)
        end=start+Fraction(count,rate)
        if end<=0:
            return
        start=max(Fraction(0),start)
        if self._observed and start<=self._observed[-1][1]:
            prior,end_prior=self._observed[-1]
            # Confirmed overlap beyond measured source/sample precision is
            # real but not a unique per-sample placement on a mono clock.
            stop=min(end_prior,end)
            tolerance=max(precision,self._endpoint_precision or precision)
            if stop-start>tolerance:
                if self._overlap_uncertain and start<=self._overlap_uncertain[-1][1]:
                    a,b=self._overlap_uncertain[-1]
                    self._overlap_uncertain[-1]=(a,max(b,stop))
                else:
                    self._overlap_uncertain.append((start,stop))
            self._observed[-1]=(prior,max(end_prior,end))
            # The endpoint uncertainty belongs to the frame defining it,
            # not a shorter overlapping frame. Equal endpoints retain the
            # more conservative measured precision.
            if end>end_prior:
                self._endpoint_precision=precision
            elif end==end_prior:
                self._endpoint_precision=max(precision,self._endpoint_precision)
        else:
            prior=self._observed[-1][1] if self._observed else Fraction(0)
            tolerance=max(precision,self._endpoint_precision or precision)
            if start>prior:
                (self._missing if start-prior>tolerance else self._uncertain).append((prior,start))
            self._observed.append((start,end))
            self._endpoint_precision=precision

    def classify(self,start,end):
        """Classify a proposed half-open interval; never fabricate speech."""
        start,end=_fraction(start),_fraction(end)
        if not 0<=start<end:
            raise ValueError("Invalid interval")
        def covers(rows):
            return any(a<=start and end<=b for a,b in rows)
        def intersects(rows):
            return any(a<end and b>start for a,b in rows)
        if intersects(self._overlap_uncertain):
            return "unknown"
        if covers(self._observed):
            return "covered"
        if covers(self._missing):
            return "absent"
        if intersects(self._observed) and intersects(self._missing):
            return "mixed"
        return "unknown"
