import copy
import unittest
from unittest.mock import AsyncMock
from tempfile import TemporaryDirectory
from pathlib import Path
from test_switchblade_candidate import V
from switchblade import OWNER,GUILD,deliver_event,instant
from switchblade_fixture import FixtureServices, FixtureJournal, RecordedProvider
from switchblade_public import PublicIntelligence


class Qualification(unittest.IsolatedAsyncioTestCase):
    def test_restart_and_interaction_conflict(self):
        with TemporaryDirectory(dir=Path.cwd()) as tmp:
            path=Path(tmp)/"fixture.sqlite"
            s=FixtureServices(path,V,{})
            s.preferences.change(OWNER,GUILD,1,visibility="private")
            oid=s.reserve("one","smp.admit",{"target":"a"})
            s.store.close()
            s=FixtureServices(path,V,{})
            try:
                self.assertEqual(s.preferences.read()["visibility"],"private")
                self.assertEqual(s.reserve("one","smp.admit",{"target":"a"}),oid)
                with self.assertRaises(ValueError):s.reserve("one","smp.admit",{"target":"b"})
            finally:s.store.close()

    async def test_ack_loss_no_second_publication(self):
        event=copy.deepcopy(V["event"])
        event.update(type="chat.global",audience="tll_public")
        event["payload"].pop("world")
        event["payload"].update(text="Hello",message_id="fixture-42")
        s=FixtureServices(":memory:",dict(V,initial=V["enabled"]),{})
        self.addCleanup(s.store.close)
        journal=FixtureJournal(event["epoch"],event["sequence"]-1)
        publish=AsyncMock(side_effect=[None,TimeoutError()])
        kwargs=dict(generation=event["game_generation"],now=instant(event["occurred_at"]),authenticated=True)
        state=await deliver_event(event,s.preferences,journal,publish,**kwargs)
        self.assertEqual(state,"uncertain")
        journal.sequence-=1
        state=await deliver_event(event,s.preferences,journal,publish,**kwargs)
        self.assertEqual(state,"uncertain")
        self.assertEqual(publish.await_count,2)

    async def test_directory_and_visual_isolation(self):
        peers={"HytaleONE":RecordedProvider({"rpg":{"observed_at":"fixture","servers":["RPG A","RPG B"]}}),
               "Hyvatar":RecordedProvider({"alex":{"observed_at":"fixture","headshot":"https://fixture.invalid/a","cape":"http://untrusted.invalid"}} ,["fixture.invalid"])}
        app=PublicIntelligence(peers)
        self.assertEqual((await app.lookup("rpg",directory=True))[0]["fields"]["servers"],["RPG A","RPG B"])
        self.assertEqual((await app.lookup("alex"))[0]["fields"],{"headshot":"https://fixture.invalid/a"})
