---
layout: page
title: How to join
permalink: /join/
---

# How to join the tee time bot

The bot books Northgate tee times for you the moment reservations open, 7 days
ahead at 6:30am. It books under **your own** Walden membership, so you connect
your Walden login once. You type it into the bot's own form, never into a chat
message, and the bot doesn't show it back to anyone. The
[Privacy Policy](/teetime/privacy/) says how it is stored and who could read it.

**Prerequisites**: You need about ten minutes, your phone, and your Walden **member number** and
**password**.

## 1. Get Telegram

Install **Telegram** from the [App Store](https://telegram.org/dl/ios) (iPhone or
iPad) or [Google Play](https://telegram.org/dl/android) (Android), open it, and
sign up with your phone number.

To keep your phone number as private as possible, go to
**Settings → Privacy and Security → Phone Number** and set **Who can see my phone
number** to **Nobody**.

## 2. Get your invite link

The group is private, so you can't find it by searching Telegram. You need an
invite link, and it isn't posted on this page.

- **Already have one?** It starts with `https://t.me/`. Go to step 3.
- **Don't have one?** Message Dax on Telegram at
  [@daxgarner](https://t.me/daxgarner) and say who told you about the bot.

Please don't pass the link on. If someone else wants to join, have them ask too.

## 3. Join the group

1. On the phone where you installed Telegram, tap the invite link. It opens the
   group in Telegram.
2. Tap **Request to Join**. You'll be let in once your request is approved,
   usually within the day.

When you're in, the bot posts a welcome message in the group with a link.

![The bot's welcome message in the group, with a link to a private chat](/teetime/assets/join/1-welcome.svg)

## 4. Connect your Walden account

1. Tap the link in the welcome message. It opens a private chat with the bot.
   Tap **Start**.

   ![The private chat with the bot, with the Start button at the bottom](/teetime/assets/join/2-start.svg)

2. The bot replies with a **Connect Walden account** button. Tap it.

   ![The bot's reply with the Connect Walden account button](/teetime/assets/join/3-connect-button.svg)

3. A form opens inside Telegram. Read it, enter your **Walden member number** and
   **password**, tick the box, and tap **Connect**. Your phone's password manager
   can fill these in.

   ![The form: member number, password, the agreement box and the Connect button](/teetime/assets/join/4-form.svg)

4. The bot checks your login with Walden, which takes a few seconds:
   - **"Connected"**: you're done.
   - **"Walden didn't accept that login"**: check it on the Walden website, then
     try again. After three wrong tries the form asks you to wait an hour, so
     your Walden account isn't locked.
   - **"Couldn't get an answer from Walden"**: nothing was saved. Try again in a
     few minutes.

**Never send your password as a chat message**, to the bot or to anyone. The form
is the only place it goes.

## 5. Book a tee time

In your private chat with the bot, just say what you want. In the group chat,
start your message by tagging the bot, `@NorthgateTeetimebot`, or it won't see it:

- `Book Saturday 8am for 4 players`
- `Book 9/20 at 12p for 2`

If that exact time isn't on the tee sheet, the bot offers the nearest real ones
for you to pick from. Then it repeats the details back and asks you to confirm.

**Reply `yes`, or nothing is booked.** Confirm the date and time first!

At 6:30am on the day reservations open, the bot races for your time and tells you what it got. If reservations for that day are already open, it books straight away instead.

You can hold one tee time per day. If you ask for a second on the same day, the
bot asks whether to replace the first.

The group's admin can also ask the bot to book a tee time for you, under your
membership. The result goes to wherever you last asked the bot for something
before they booked it, which may be the group. Commands such as `/status` don't
count. If you'd rather they didn't book for you, tell them.

## Managing your login

Send these to the bot in your private chat:

| Command | What it does |
|---|---|
| `/status` | Says whether your login is connected and when Walden last accepted it. It never shows the login itself. |
| `/login` | Opens the form again. Use it after you change your Walden password. |
| `/forget` | Deletes your saved login, cancels bookings the bot hasn't made yet, and takes your name and Telegram account off your booking history. A booking still to be played keeps your Telegram account until a day or so after it is played. It asks you to confirm first. |

**Before you leave the group, send `/forget confirm`.** Leaving on its own
deletes your login and cancels those bookings, but your booking history keeps
your Telegram account, and the bot stops answering you afterwards. Tee times
already reserved at the club are yours either way. Cancel those with the club if
you need to.

## Questions

Message Dax on Telegram at [@daxgarner](https://t.me/daxgarner). How your
information is handled is in the [Privacy Policy](/teetime/privacy/), and the
rules are in the [Terms](/teetime/terms/).
