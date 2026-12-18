from pathlib import Path
import secrets

if not Path(".env").exists():
    keys = "POSTGRES_PASSWORD INTERNAL TRACE_KEY ALICE ANTON BORIS OLGA"
    with open(".env", "x") as f:
        for key in keys.split():
            print(key + "=" + secrets.token_hex(24), file=f)
Path("runs").mkdir(exist_ok=True)
Path("models").mkdir(exist_ok=True)
