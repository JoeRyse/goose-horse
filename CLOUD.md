# Running app2.py without the PC

The same `app2.py` runs on Streamlit Community Cloud (free) and opens in a phone browser. `cloud_mode.py` holds everything that differs from the PC.

## Set up once

1. **New Gemini key.** Create it at [Google AI Studio](https://aistudio.google.com/api-keys), in a project with a monthly spend cap (Spend page > Monthly spend cap). Don't reuse a key that has been in this repository. Never put the new one in the repository.
2. **Deploy.** At [share.streamlit.io](https://share.streamlit.io), sign in with GitHub and choose **Create app**. Repository `JoeRyse/goose-horse`, branch `main`, file `app2.py`. Before you press Deploy, open **Advanced settings**, choose Python 3.12, and paste this into **Secrets** with your own values:

   ```toml
   GEMINI_API_KEY = "your new key"
   APP_PASSWORD = "a long password you use nowhere else"
   ```

   The app stays locked until the password is set and is at least 12 characters.
3. **Make it private.** In the app, **Share** > turn off **Make this app public**. You then sign in with your own email before you even reach the password. Apps from a public repository start public.
4. **On the PC**, run `git pull` once in the project folder, so that the PC has these changes too.

## What Gemini costs

Under **Gemini setup**, above the Analyze button, choose how a card is analyzed:

- **Current: two calls per race.** One model copies out the program, and the handicapping model rates the race.
- **New: one call per race, costs less.** Each race goes straight to the handicapping model. It asks for Google's half-price Flex rate first. If that is full or takes over 5 minutes, it pays the standard rate for that race, and after two such failures for the rest of the card.
- **New, with Gemini Helium.** The same, but with Helium, Hydrogen's successor at the same price per token. To go back, pick one of the setups above.
- **Compare both on this card.** Runs and pays for the current and new setups, keeps the current setup's picks on the card, and shows the two side by side.
- **Compare Hydrogen and Helium, one call each.** The same for the two models, keeping Hydrogen's picks on the card.

Each finished card shows its estimated cost. Prices are listed at the top of `gemini_api.py` and need updating when Google changes them. Your bill in Google AI Studio is the final word.

## Using it

- Choose the category, region and track at the top, upload the PDF, and press **Analyze**. You can lock the phone. The analysis carries on, and the card is there when you come back.
- **Download card for PC** saves the picks as a `.json` file. On the PC, use **Open a finished card**, choose that file, then **Save & Publish**. That puts the card in the web app and the betting history.

## Track record

Every analysis saves a small copy of the card, with the time and app version, before the race. On the PC it goes to `logs/track_record`. The cloud app forgets its files when it restarts, so it needs a private GitHub repository to keep them:

1. Create a **private** repository, for example `exacta-track-record`. Don't use this one: every push here restarts the app.
2. In GitHub, go to Settings > Developer settings > [Fine-grained tokens](https://github.com/settings/personal-access-tokens/new). Choose **Only select repositories** and pick that repository. Under permissions, set **Contents** to **Read and write**. Note the expiry date: saving stops when the token expires, and the app says so after each analysis.
3. In the app's Secrets, add these two lines above any `[section]`:

   ```toml
   TRACK_RECORD_REPO = "JoeRyse/exacta-track-record"
   TRACK_RECORD_TOKEN = "your token"
   ```

   Put the same two lines in `.streamlit/secrets.toml` on the PC to see one combined record. Git ignores that file.

After the races, paste the results under **Results**, then press **Score my cards** at the top of **Performance Analytics**.

## Limits

- The cloud app doesn't publish, and keeps only the track record above. Download any card you want to keep. Finished cards disappear when the app restarts, which includes every push to GitHub.
- A push to GitHub during an analysis can interrupt it.
- Performance Analytics shows the history as of the PC's last push. Enter results on the PC.
- After 12 hours without a visit the app sleeps. Opening it wakes it up, which takes a minute or so.
