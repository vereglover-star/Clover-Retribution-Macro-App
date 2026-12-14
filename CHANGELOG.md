# yeahhvere's Clover Macro

The number is shown at the top of the macro's first screen. It goes up with every change.

## 1.9.4 (2026-12-12)

- Fixed anti screen-shake leaving the skill tree open. It decided "the skill tree is open" from one tiny dark
  patch of the screen, so dark ground looked like it and the macro opened the tree itself. It now looks for
  the "Skill Points" label, presses the key again if the tree stayed open, and clicks the red X after that.
  No "Pick spot" setup is needed any more.
- Aim lock never takes its picture while the skill tree is open, and meditation closes the tree first
  (the wrongly opened tree is the likely reason meditation was failing).

## 1.9.3 (2026-12-12)

- The union key now waits until three seconds after your last spell. Pressed during a spell's animation the
  game ignored it, so it sometimes took three presses to switch the union on.

## 1.9.2 (2026-12-12)

- The union key is pressed even when your health is low. The macro used to look for red on the left half of
  the health bar, so below roughly three quarters health it thought the screen was hidden and did not press.
- The union bar is watched while you meditate, so the wait is timed from when the union really ran out.

## 1.9.1 (2026-12-12)

Devil union comes first.

- After Start nothing is cast until the union bar is on screen. If it won't switch on (for example it is
  still refilling), your moves start after about half a minute and it keeps trying.
- If the union disappears before it could have run out (you died, or it got switched off), it is switched
  straight back on instead of waiting for a refill.
- Low health no longer stops the union key from ever being pressed.

## 1.9 (2026-12-12)

Devil union training starts reliably.

- The wait between unions no longer creeps upward. The old "learned" refill time grew a little every cycle
  until the union was only switched on every 25 minutes. It is now a steady 8 minutes.
- A key press the game ignores is retried after a few seconds instead of after a minute or more.
- Your moves pause for about two seconds while the union key is pressed, so the game isn't busy casting.
- A spell's purple flash can no longer restart the wait.
- Recent messages now say when the union is actually on and when it runs out.

## 1.8 (2026-12-12)

**Return to spot (Skill Macro, new, off by default)**
- Remembers where you stand when you press Start. If you get hit or pushed, it taps W A S D to walk you back,
  checking the view after every tap.
- Only for short pushes (about a few steps) while the camera stays still. If it can't recognise your start view
  (pushed too far, camera turned, or too dark at night) it does not walk and says so.
- On Home under "What runs" ("Start spot"), and in the Aim lock card on the Moves page.

## 1.7 (2026-12-12)

**Aim lock (Skill Macro, new, off by default)**
- Remembers the view at your first cast and keeps your moves on that spot: it waits out the screen shake and
  finds the spot again before each cast and right before the click.
- It can't undo a move that carries your character somewhere else; it then says so and locks on to the new view.
- On Home under "What runs", and on the Moves page with a Test button.
- The old anti screen-shake timer is unchanged.

## 1.6 (2026-12-12)

**Meditation (Skill Macro)**
- It now checks that your mana is really rising. If not, it tries your weapon and grimoire the other way,
  and remembers what worked.
- Afterwards it puts your hands back as they were and checks that a move casts.
- A loading or teleport screen is no longer read as "out of mana".
- It tells you when it couldn't test casting (wrong loadout) or moves won't cast (vampire form).
- The mana bar is found by itself, and nothing is read or pressed while another window covers Roblox.
- One meditation setting for all loadouts (each had its own, so switching changed it).
- It has its own page, with a "Meditate once now" button.
- Home says "Paused - click into Roblox" when that is why nothing is happening.

## 1.5 (2026-12-12)

**Skill Macro**
- New: **Devil union training**. Switch it on and it presses T to start your union, waits for it to run out,
  waits for the refill and does it again. It learns how long a refill takes.
- New, simpler screen: Home, Moves, Union and Settings.
- If the hotbar moved because the window size changed, it finds it again when you press Start.
- Lighter on slower PCs while it waits for moves to be ready.

## 1.4 (2026-12-11)
**Pop-ups**
- They are now looked for during the minigame too. Before, an "Ok" box sat there until the round ended.
- Outside the minigame they are noticed in under a second. Before, each look searched both screens and the
  next one could be up to 10 seconds later.

**New layout**
- The app opens straight into the macro you used last, already drawn. "All macros" goes back to the menu.
- Sidebar: Home, Setup, Stats, Settings. Everything else is a tab inside Settings.
- Home shows what the macro is doing, and each ticked spell as Waiting, Training now or Maxed.
- Stats shows plain spell names and hides moves you never trained.

## 1.3 (2026-12-11)
- A maxed skill no longer ends the run: the macro moves on to the next ticked one.
  - It reads the skill names on your hotbar and checks for the third gold clover, so saved screen positions
    that no longer fit can't hide it.
  - If the wisp's list no longer offers the skill (checked twice), that also counts as maxed.
- Switching pages in the macro window is much faster.

## 1.2 (2026-12-11)
Made for running overnight.
- "Study Again did not close - stopping": the click is now a real mouse movement onto the button. If Study Again
  still doesn't react it is tried once more, then the macro leaves and starts the cycle again.
- One problem no longer ends the run. It waits a little and tries again, and only stops after 12 problems in a row
  with no round in between (or 3 paid trainings in a row that never start a round, so gold isn't wasted).
- Gold clovers on top of the orange magic circle are found.
- "Ok" pop ups are clicked where the button actually is, anywhere in the game window.
- The move list is only searched while Roblox is in front.
- If something covers Roblox for 2 minutes, the macro brings Roblox back by itself.
- Cleaner Main page.

## 1.1 (2026-12-11)
- Red clovers over the floor, tables or books are no longer missed (the round seemed to freeze on them).
- A new clover appearing right beside one just clicked is clicked straight away.

## 1.0 (2026-12-11)
- New name and its own version number.
- Skills are found after they level up; I / II / III are read correctly.
- Start from anywhere: beside the wisp, its menu, the skill list, mid-minigame or the results screen.
- Remembers the last skill trained and an unfinished paid round.
- No more E + Space loop at the wisp; "Clover Training II (wisp)" added as its own option.

Built on VunVun's Macro v6.5.2 by Vunoxoulia (VunVun). Earlier repairs are listed in UPGRADE_REPORT.md.
