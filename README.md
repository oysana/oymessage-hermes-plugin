# OyMessage for Hermes

OyMessage is a client for your own Hermes: chats, Home panels and OpenUI cards. Your Hermes serves the page and signs you in. There is no OyMessage account or server in between.

## Install

```bash
hermes plugins install oysana/oymessage-hermes-plugin --enable
```

Then open [oymsg.vercel.app](https://oymsg.vercel.app). It shows the commands that turn on sign-in and takes you to your Hermes.

## Update from a version with pairing links

```bash
hermes plugins update oymessage
```

Restart Hermes and sign in once with your Hermes password. Old pairing links and browser keys no longer work.
