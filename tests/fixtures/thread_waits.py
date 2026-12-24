"""One thread chat's ledger, driven through the storage interface: briefs, a person's turns, process launches a brief
waits on, and the completions that follow. Works on every backend."""
import json
from types import SimpleNamespace

from persistence.authority.admissions import QueuedFold
from persistence.conversation.sessions import NewSession
from session_rules.launches import MAX_FOLLOW_UPS


def completion_id(process_id):
    """The identity the gateway admits a finished process under."""
    return json.dumps(["completion", process_id, 1.0])


def process_launch(process_id, *, profile="default", session_id="thread", title="just build"):
    """The launch record of a background process, as ``tools.process_launches`` writes it."""
    return {"launch_id": "process:" + process_id, "kind": "process", "launcher_profile": profile,
            "launcher_session_id": session_id, "child_profile": profile, "title": title, "backend_ref": process_id}


class ThreadLedger:
    def __init__(self, store, session_id="thread", *, epoch=None):
        self.store, self.session_id = store, session_id
        if epoch is None:
            store.sessions.create(NewSession(session_id=session_id, source="gui"))
            epoch = store.runtime.begin_epoch(instance_id="owner")
        self.epoch = epoch

    def admit(self, request_id, *, principal_id="human", payload=None, **extras):
        record, _ = self.store.admissions.admit(
            epoch=self.epoch, principal_id=principal_id, session_id=self.session_id, request_id=request_id,
            payload=payload or {"text": request_id}, **extras)
        return record

    def brief(self, name):
        """A message the lead's ``thread`` tool sent."""
        return self.admit("thread-send-" + name, payload={"text": name, "finite": True})

    def completion(self, *process_ids, fold=None):
        """Admit the completion of these processes, folded into the queued completion ``fold`` when given."""
        identities = sorted({completion_id(p) for p in process_ids})
        descriptor = {"target": self.session_id, "identities": identities}
        return self.admit(
            completion_id(process_ids[-1]), principal_id="automation:local:" + self.session_id,
            payload={"text": "finished: " + ", ".join(process_ids), "local_automation_v1": descriptor},
            fold=None if fold is None else QueuedFold(fold.admission_id, frozenset()))

    def claim(self):
        return self.store.admissions.claim(epoch=self.epoch, session_id=self.session_id)

    def settle(self, claimed, outcome="completed", reply="done"):
        return self.store.admissions.settle(
            epoch=self.epoch, admission_id=claimed.admission_id, generation=claimed.generation, outcome=outcome,
            result={"result": {"final_response": reply, "messages": []}, "usage": {}})

    def cancel(self, record):
        return self.store.admissions.cancel(epoch=self.epoch, admission_id=record.admission_id)

    def arm(self, process_id, root, *, cap=MAX_FOLLOW_UPS, **launch):
        return self.store.sessions.arm_wait(
            process_launch(process_id, **{"session_id": self.session_id, **launch}),
            root_admission_id=root.admission_id, cap=cap)

    def exit(self, process_id, cause="success"):
        """The process ended: its launch is finished. Its result is still owed."""
        self.store.sessions.finish_launch("process:" + process_id, cause)

    def release(self, process_id, reason, consumer=None):
        return self.store.sessions.release_wait(
            "process:" + process_id, reason, consumer=consumer and consumer.admission_id)

    def stop(self):
        return self.store.sessions.release_thread_waits([self.session_id], epoch=self.epoch)

    def wait(self, process_id):
        return self.store.sessions.get_wait("process:" + process_id)

    def is_waiting(self, process_id):
        return self.wait(process_id).awaited

    def row(self, record):
        return self.store.admissions.get(admission_id=record.admission_id)

    def waiting_brief(self, name="one", *process_ids):
        """A brief that armed these processes, ended its turn and is now owed their results."""
        self.brief(name)
        turn = self.claim()
        for process_id in process_ids:
            assert self.arm(process_id, turn)
        self.settle(turn, reply="started")
        return turn


def summary(wait):
    """The part of a wait most tests assert on."""
    return SimpleNamespace(awaited=wait.awaited, reason=wait.release_reason, root=wait.root_admission_id,
                           turn=wait.continuation_admission_id)
