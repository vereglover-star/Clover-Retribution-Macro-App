# yeahhvere's Clover Macro

The number is shown at the top of the macro's first screen. It goes up with every change.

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
