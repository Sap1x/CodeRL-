"""Opt-in integration run. Owns all containers it creates, uses only the bundled fixture."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time
import uuid

from coderl.engine import review
from coderl.sources import EXAMPLES, git, git_changes, verify_suite
from coderl.store import Store
from coderl.worker import LOCAL, process


def database():
    name = "coderl-pg-" + uuid.uuid4().hex
    password = secrets.token_hex(24)
    subprocess.run(["docker","run","--rm","-d","--name",name,
                    "-p","127.0.0.1::5432","-e","POSTGRES_PASSWORD","postgres:16-alpine"],
                   env={**os.environ,"POSTGRES_PASSWORD":password}, check=True)
    try:
        port = subprocess.check_output(["docker","port",name,"5432/tcp"], text=True).strip().split(":")[-1]
        for _ in range(60):
            status = subprocess.run(["docker","exec",name,"pg_isready","-q","-h","127.0.0.1","-U","postgres"])
            if status.returncode == 0:
                break
            time.sleep(1)
        store = Store(f"postgresql://postgres:{password}@127.0.0.1:{int(port)}/postgres")
        for i in range(12):
            store.enqueue(LOCAL,"example","Refund",str(i),{},key=str(i))
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _:process(store),range(15)))
        assert sum(results)==12
        entries = store.list([LOCAL])
        assert len(entries)==12
        assert all(i["failed"]==2 and i["attempts"]==1 for i in entries)
        assert LOCAL in store.locals()
        store.decide(entries[0]["id"],0,[LOCAL],"test","accepted","ok")
        assert store.memory(LOCAL)[0]["note"]=="ok"
        assert len(list(store.training(LOCAL)))==1
        print("PostgreSQL · all 12 jobs completed once, feedback retained")
    finally:
        subprocess.run(["docker","rm","-f",name],check=True)


def suite():
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        git(root,"init","-b","main")
        git(root,"config","user.name","CI")
        git(root,"config","user.email","ci@example.invalid")
        shutil.copy(EXAMPLES/"base"/".coderl.json",root)
        (root/"test_orders.py").write_text(
            "from orders import OrderProcessor\n"
            "def test_last_day():\n"
            "    shop = OrderProcessor()\n"
            "    shop.processed_orders = [dict(id=0, total=1000)]\n"
            "    assert shop.get_refund_amount(0, 30) == 1000\n")
        for stage in ("base","head"):
            shutil.copy(EXAMPLES/stage/"orders.py",root)
            git(root,"add",".")
            git(root,"commit","-m",stage)
        changes, contracts, _, base, head=git_changes(root,"HEAD~","HEAD")
        results=verify_suite(root, base, head, review(changes,contracts),"coderl-suite:ci")
        print("Docker suite", results)
        assert results == {stage:{"generated":outcome,"suite":outcome}
                           for stage,outcome in (("base","passed"),("head","failed"),("candidate","passed"))}


if __name__=="__main__":
    suite()
    database()
