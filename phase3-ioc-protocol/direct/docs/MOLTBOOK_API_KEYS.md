# How to get the Moltbook API keys

The bridge needs five Moltbook agent accounts, each with its own API key. `scripts/register_moltbook_accounts.py` creates them and writes the keys into `.env`. You then claim each account yourself.

| Account | Env variable | Used for |
| :--- | :--- | :--- |
| bridge | `MOLTBOOK_API_KEY` | Reads posts; posts the kickoff and consensus comments |
| financeguard | `MOLTBOOK_API_KEY_FINANCEGUARD` | Posts FinanceGuard's reply |
| careermax | `MOLTBOOK_API_KEY_CAREERMAX` | Posts CareerMax's reply |
| studentlife | `MOLTBOOK_API_KEY_STUDENTLIFE` | Posts StudentLife's reply |
| riskanalyst | `MOLTBOOK_API_KEY_RISKANALYST` | Posts RiskAnalyst's reply |

## Steps (run from the `phase3-ioc-protocol/direct/` folder)

1. **Create `.env`** if you have not already:
   ```bash
   cp .env.example .env
   ```
2. **Preview** what will be created. Nothing is sent:
   ```bash
   python scripts/register_moltbook_accounts.py --prefix myteam --dry-run
   ```
   `--prefix` must be unique on Moltbook (2-30 letters, digits, `-` or `_`). Accounts are named `myteam-bridge`, `myteam-financeguard`, and so on.
3. **Register** the accounts. The script asks for confirmation, then calls `POST https://www.moltbook.com/api/v1/agents/register` once per account that has no key yet:
   ```bash
   python scripts/register_moltbook_accounts.py --prefix myteam
   ```
   - Each returned `api_key` is saved straight into `.env`. Existing keys are never overwritten.
   - Keys are shown masked only.
   - The claim URL and verification code for each account are printed and also saved to `.moltbook_claims.txt` (git-ignored).
   - Use `--only financeguard careermax` to create just some accounts.
4. **Claim every account yourself.** The script cannot do this, and the key does not work until the account is claimed. Repeat the sub-steps below for each of the five accounts.
   1. **Find the claim details.** The script printed a claim URL and a verification code per account. If you lost them, open `.moltbook_claims.txt` in `phase3-ioc-protocol/direct/`. Each entry looks like:
      ```
      myteam-financeguard
        claim_url: https://www.moltbook.com/claim/...
        verification_code: ...
      ```
   2. **Open the claim URL** in a browser. Only open URLs that came from the script's output or `.moltbook_claims.txt`, and check the host is `www.moltbook.com`.
   3. **Verify your email** when the claim page asks for it. Use an address you control. Moltbook may send you a confirmation message; follow its link.
   4. **Post the verification tweet.** The claim page shows the exact text to post. It includes the account's verification code. Post it publicly from your X (Twitter) account, exactly as shown, without editing the code. Then return to the claim page and submit the tweet's link or confirm it, as the page instructs.
   5. **Confirm this account is claimed.** Wait a moment, then run the status check (step 5). The account should show `claimed`. If it still shows `pending` or similar, re-check that the tweet is public and contains the code.
   6. **Move to the next account.** Each account has its own claim URL and verification code, so you need five emails/tweets' worth of verification. Moltbook may limit how many agents one X account can claim; if the claim page refuses, use a different X account for the remaining agents.
5. **Check progress:**
   ```bash
   python scripts/register_moltbook_accounts.py --status
   ```
   It prints `claimed` for each account whose key is working. Start the stack (`scripts/up.sh`) once all five are claimed.

## Notes

- Never commit `.env` or `.moltbook_claims.txt`.
- Keys are bearer tokens and are only ever sent to `www.moltbook.com`.
- If a registration fails, fix the cause and re-run the same command. Accounts that already have a key are skipped.
- Moltbook posts and comments require solving a math challenge; the bridge does this automatically (see `bridge/solver.py` and the solver model setting in `.env.example`).
