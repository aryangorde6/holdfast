import asyncio
import getpass
from pathlib import Path

from .audit import Audit


class RunKilled(RuntimeError):
    pass


class KillSwitch:
    def __init__(self, directory: Path):
        self.marker = directory / "KILL"
        self.last = directory / "last-resumed-kill"

    def generation(self):
        try:
            stat = self.last.stat()
        except FileNotFoundError:
            return None
        return stat.st_ino, stat.st_ctime_ns

    def trigger(self):
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.touch()

    def resume(self, traces: Path) -> bool:
        audit = Audit(traces)
        try:
            audit.event("run_start", step="resume")
            actor = getpass.getuser()
            audit.event("decision", step="resume", decision="clear kill", reason=actor)
            try:
                self.marker.replace(self.last)
                cleared = True
            except FileNotFoundError:
                cleared = False
            audit.event("run_end", status="resumed" if cleared else "already clear")
            return cleared
        finally:
            audit.close()

    def stopped(self, generation):
        return self.marker.exists() or generation != self.generation()

    async def watch(self, generation, pipeline):
        while not self.stopped(generation):
            await asyncio.sleep(0.025)
        pipeline.cancel()
