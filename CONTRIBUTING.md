# Contributing

Thanks for helping improve Zev Movies Auto-Filter Bot.

1. Fork the repository and create a branch from `main`.
2. Set up a virtual environment and install `requirements-dev.txt`.
3. Keep changes small and focused; add or update tests in `tests/` for any behaviour change.
4. Before opening a pull request, run:

   ```bash
   python tools/quality.py --skip-install
   python tools/secret_scan.py
   ```

   Both must pass.
5. Describe what changed and why in the pull request.

Rules:

- Never commit secrets or personal data: no tokens, API hashes, MongoDB URIs,
  real Telegram IDs, usernames, invite links or `.env` / `*.session` files.
  Use obvious placeholders such as `-1001234567890` or `https://t.me/+xxxx` in tests.
- New settings go in `.env.example` (with a comment) or in the bot's database
  config with an empty default, and the code must work when they are not set.
- Be kind in issues and reviews.

By contributing you agree that your work is released under the [MIT License](LICENSE).
