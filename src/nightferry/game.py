# @author Daniel McCoy Stephenson
"""The game: a save slot, the state, the scenes, and the loop that runs
them. Front-end agnostic - see tak.ui."""

import json
import os
import shutil
from datetime import datetime

from jsonschema.exceptions import ValidationError

from tak import Prompt
from tak.saves import (
    SaveFileManager,
    chooseSlot,
    syncBrowserSaves,
    validateAgainstSchema,
)
from tak.ui import UIType, createUserInterface

from nightferry import achievements, endings, premise, progression, scenes, stills
from nightferry.lastboat import endings as lastEndings
from nightferry.lastboat import premise as lastPremise
from nightferry.lastboat import scenes as lastScenes
from nightferry.config import Config
from nightferry.header import buildHeader
from nightferry.state import (
    LAST_BOAT,
    SAVE_FILENAME,
    SCHEMA_PATH,
    State,
    formatClock,
    migrate,
)

TITLE = "Night Ferry"
TAGLINE = "one crossing, six passengers, and a cabin booked but empty"
ENV_PREFIX = "NIGHTFERRY"
OPENING_PROMPT = (
    "The ramp is up and the engines are turning. What would you like to do?"
)

# Which front-end the game runs. The rest of the game is front-end agnostic.
INTERFACE_TYPE = UIType.CONSOLE


def describeSlot(metadata):
    """The save menu's summary of a slot: "1:20 am, 6 known", or on the last
    night boat "last boat, 1:20 am, 6 known"."""
    prefix = "last boat, " if metadata.get("crossing") == LAST_BOAT else ""
    if metadata.get("ending"):
        return "%sdocked - %s, %d known" % (
            prefix,
            metadata["ending"],
            metadata.get("known", 0),
        )
    return "%s%s, %d known" % (
        prefix,
        metadata.get("time", "?"),
        metadata.get("known", 0),
    )


def slotMetadata(slotPath, data):
    """The save menu's fields for a slot. The manager only calls this once
    the file has parsed as JSON; a file that parses but is not a save (a
    minute of "ten") is described as damaged rather than raising here, and
    load() will refuse it properly against the schema."""
    try:
        state = State.fromDict(data)
        if not isinstance(state.minute, int) or isinstance(state.minute, bool):
            raise TypeError("minute is not a number")
        return {
            "time": formatClock(max(0, state.minute)),
            "known": len(state.facts),
            "ending": endingName(state) if state.over else None,
            "crossing": state.crossing,
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        return {"time": "damaged", "known": 0, "ending": None}


def endingName(state):
    return (lastEndings if state.lastBoat else endings).name(state)


def buildScenes(game):
    """The places for the crossing being played."""
    if game.state.lastBoat:
        return lastScenes.build(game)
    return scenes.build(game)


def _removeIfThere(path):
    try:
        os.remove(path)
    except OSError:
        pass


# @author Daniel McCoy Stephenson
class NightFerry:
    # Saving is on unless a damaged save has to be left alone (_leaveDamagedSlot).
    savingOff = False

    def __init__(self, interfaceType=INTERFACE_TYPE):
        self.running = True
        self.spoke = False
        # Where closing the notebook goes back to.
        self.returnTo = "saloon"
        self.config = Config()
        self.saveFileManager = SaveFileManager(
            self.config.dataDirectory,
            primaryFile=SAVE_FILENAME,
            readMetadata=slotMetadata,
        )
        self.failedLoad = None

        self.state = State()
        self.prompt = Prompt(OPENING_PROMPT)
        self.ui = createUserInterface(
            interfaceType,
            self.prompt,
            lambda: buildHeader(self),
            title=TITLE,
            tagline=TAGLINE,
            envPrefix=ENV_PREFIX,
        )
        # The picture over each place's menu in the browser (RFC 0025).
        self.stillAlts = stills.load()

        chosen = chooseSlot(
            self.ui,
            self.saveFileManager,
            TITLE + " - Save Files",
            describeSlot,
            welcome=TITLE,
        )
        if chosen is None:
            # Ending the run rather than the process, so the front-end still
            # gets its cleanup() - play() does nothing but that.
            self.running = False
            return

        kind, _ = chosen
        savePath = self.saveFileManager.get_save_path(SAVE_FILENAME)
        if kind == "load" and os.path.exists(savePath):
            self.load(savePath)
            if self.failedLoad:
                self._preserveDamagedSave(savePath)
            elif self.state.minute > 0 or self.state.facts:
                self.prompt.text = "%s. What would you like to do?" % self.state.clock
        # A loaded save may predate an unlock, or have earned one since.
        progression.catchUp(self.state)
        self.scenes = buildScenes(self)
        # Achievements reported to arcade this run (tak.arcade.unlock is
        # idempotent; this only keeps one run from repeating itself). A loaded
        # save reports what it has already earned - an ending reached on 0.1.0
        # included.
        self.awarded = set()
        achievements.award(self, loaded=True)
        # A brand-new crossing opens on who you are and why, once.
        self.showOpening = kind == "new" or (
            self.state.minute == 0 and not self.state.facts
        )

    # --- the scenes' hooks ------------------------------------------------
    def learn(self, factId):
        """Promote something to knowledge. Returns True if it was new."""
        return self.state.learn(factId)

    # --- play -------------------------------------------------------------
    def play(self):
        try:
            if self.running:
                self._runGameLoop()
        finally:
            self.ui.cleanup()

    def sailTheLastBoat(self):
        """From the first crossing's epilogue: begin the last night boat in
        this same save. Returns the scene to show next."""
        self.state.sailAgain()
        self.scenes = buildScenes(self)
        self.returnTo = "saloon"
        self.prompt.reset()
        self.ui.showDialogue(lastPremise.opening(self.state))
        self.save()
        return self.state.location

    def _runGameLoop(self):
        if self.showOpening:
            self.ui.showDialogue(
                lastPremise.opening(self.state)
                if self.state.lastBoat
                else premise.OPENING
            )
            self.showOpening = False
        while self.running:
            unlock = progression.getNextUnlock(self.state)
            if unlock is not None:
                self.ui.showDialogue("[%s]" % unlock["announcement"])
            current = self.state.location
            if current not in self.scenes:
                current = self.state.location = (
                    "epilogue" if self.state.over else "saloon"
                )
            stills.show(self.ui, current, self.stillAlts)
            nextScene = self.scenes[current].run()
            self.save()
            achievements.award(self)
            if nextScene == scenes.QUIT:
                self.running = False

    # --- persistence ------------------------------------------------------
    def save(self):
        data = self.state.toDict()
        validateAgainstSchema(data, SCHEMA_PATH)
        if self.savingOff:
            return
        path = self.saveFileManager.get_save_path(SAVE_FILENAME)
        # Written beside the save and swapped in once complete: opening the
        # save itself with "w" empties it first, so a crash or a full disk
        # there would leave neither the old run nor the new one.
        temporaryPath = path + ".tmp"
        try:
            with open(temporaryPath, "w", encoding="utf-8") as saveFile:
                json.dump(data, saveFile, indent=2)
            os.replace(temporaryPath, path)
        except OSError:
            _removeIfThere(temporaryPath)
            raise
        syncBrowserSaves()

    def load(self, path):
        try:
            with open(path, "r", encoding="utf-8") as saveFile:
                data = json.load(saveFile)
            validateAgainstSchema(data, SCHEMA_PATH)
            # An older save (0.1.0 wrote version 1) is brought forward in
            # memory; the file on disk is rewritten in the new shape only by
            # the next save(), after the player's next action.
            data = migrate(data)
            validateAgainstSchema(data, SCHEMA_PATH)
            self.state = State.fromDict(data)
        except (ValueError, ValidationError, OSError, KeyError, TypeError) as error:
            # A failed load leaves a fresh state in place of the player's run,
            # and save() writes it back after the very next action - so the
            # bytes that failed are copied aside before play() is reached.
            self.failedLoad = "%s: %s" % (os.path.basename(path), error)
            self.state = State()

    def _preserveDamagedSave(self, path):
        """Keep the bytes of a save that would not load, and tell the player.

        Copied aside if possible, and the slot is then played on. If not, the
        slot is left alone: play moves to a free slot, or is not saved at all
        when there is none, because save() would overwrite the only copy."""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = "%s.damaged-%s" % (path, stamp)
        try:
            shutil.copy2(path, backup)
            outcome = (
                "You'll start a fresh crossing in this slot. A copy was kept at %s."
                % backup
            )
        except OSError:
            _removeIfThere(backup)  # half a copy would pass for a rescued save
            outcome = self._leaveDamagedSlot()
        self.ui.showDialogue(
            "This save could not be read (%s). %s" % (self.failedLoad, outcome)
        )

    def _leaveDamagedSlot(self):
        """Point save() away from the selected slot. Returns what to say."""
        freeSlot = self.saveFileManager.get_next_available_slot()
        if freeSlot is None:
            self.savingOff = True
            return (
                "It could not be copied aside, so it was left as it is. No other "
                "slot is free: you can play a fresh crossing, but it will not be saved."
            )
        self.saveFileManager.select_save_slot(freeSlot)
        return (
            "It could not be copied aside, so it was left as it is. You'll start "
            "a fresh crossing in slot %d instead." % freeSlot
        )
