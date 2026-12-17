# NeuralJohnson

## Install

### Twitch login (once)
The bots log in with OAuth Device Code Flow: no password is stored, the server needs
no open ports, and tokens renew themselves.

1. Create one Twitch app at https://dev.twitch.tv/console/apps (it serves every bot):
   - OAuth Redirect URL: `http://localhost` (not used, but the form needs one)
   - Category: Chat Bot
   - Client Type: **Confidential**
2. Save its Client ID and a new Client Secret on the server:
   > python auth.py app
3. For each bot account, run:
   > python auth.py add <botname>

   then, in any browser logged in **as that bot account**, open the link it prints
   and approve the code. The tokens are saved next to the bot folders (`../tokens`).
4. Check an account at any time with:
   > python auth.py check <botname>

You only repeat step 3 if the bot account's password changes, the app is disconnected
from it in Twitch's Connections settings, or Twitch revokes the token.
If that happens the bot logs `Can't log in` and retries every few minutes, so running
step 3 again brings it back without a restart.

### Bot
- Fill out the conf.py file with the bot's login name (lower case).
- Fill out initializeDatabase.py with the settings you would like.

Initialize the database
> python initializeDatabase.py

Run the bot
> python markovChain.py

The folder /util has a script and basic outline for running multiple bots.
