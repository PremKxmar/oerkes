"""Create .env with fresh random API keys and secrets for local development.
Keys that already exist in .env are kept.

    python -m scripts.init_env
"""
import secrets

from scripts.env import ROOT, set_env_values

GENERATED = [
    "BANK_A_API_KEY", "BANK_B_API_KEY", "BANK_C_API_KEY", "BANK_D_API_KEY",
    "BANK_A_ADMIN_KEY", "BANK_B_ADMIN_KEY", "BANK_C_ADMIN_KEY", "BANK_D_ADMIN_KEY",
    # partner client secrets used by POC 5 to refresh integration credentials
    "INT_B_BILLPAY_CLIENT_SECRET", "INT_B_CARD_CLIENT_SECRET", "INT_D_BILLPAY_CLIENT_SECRET",
    "CONTROL_API_KEY",
]
DEFAULTS = {
    "BANK_A_API_URL": "http://127.0.0.1:8101/bank-a",
    "BANK_B_API_URL": "http://127.0.0.1:8102/bank-b",
    "BANK_C_API_URL": "http://127.0.0.1:8103/bank-c",
    "BANK_D_API_URL": "http://127.0.0.1:8104/bank-d",
    "LLM_PROVIDER": "none",
    "ORCHESTRATOR": "local",
}


def main():
    path = ROOT / ".env"
    existing = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                existing[k.strip()] = v.strip()
    values = {k: secrets.token_urlsafe(24) for k in GENERATED if not existing.get(k)}
    values.update({k: v for k, v in DEFAULTS.items() if k not in existing})
    set_env_values(values, path)
    print(f"Wrote {len(values)} new values to {path} (existing values kept).")


if __name__ == "__main__":
    main()
