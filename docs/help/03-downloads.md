# 3. Downloads

**Library › Downloader** fetches videos from an address or a search. It uses yt-dlp
and is meant for private use. Whether you may keep a copy is for you to check.

## From an address

Paste a video or playlist address and choose where it goes:

- **Staging folder**, to look at first and sort below.
- **A library folder**, where it's ready to schedule as soon as it arrives.

Add as many as you like. They download one at a time.

## The wish list

Each channel has a list of programmes it would like to have.

1. Press **Create this folder** once. The channel gets a folder of its own among
   your programmes, with one inside for each type. If another channel uses the whole
   of that library folder, it can show them too, and the page says so.
2. Add titles, or start from a ready-made list if you have one in `config/wish_lists`. **Have it** means the library
   already has files of that name.
3. Press **Search** on a title. Tick a playlist to see what's in it: the videos you
   don't have are ticked for you, with the hours and a rough size underneath.
4. **Download Selected** puts them in that title's folder, tagged with its type.

**To limit what is fetched**, edit a title (✎) and give it a shortest and longest
length, and a number under **How many at a time**. Only that many are ticked, leaving
out what you have or have asked for, so opening the same playlist later gives you
the next few.

## Searching

**Search YouTube** does the same for anything, with its own length and number
limits. Playlists can be opened to pick from.

## The queue

The queue survives a restart or a power cut. What was waiting carries on about two
minutes after the station is back, and a video that was part-way through continues
from there.

Open a finished job to see how each video fared. **↻** tries one again, and **Retry**
tries all that failed. A video that is private, for members only, or not shown in
this country will only fail again.

**If YouTube refuses**, the queue says so and stops asking. YouTube does this to a
connection that has asked for a lot, and its message talks about signing in to show
you're not a bot. Nothing is lost: your list waits, and is tried again by
itself after 3 hours, then 6, 12 and 24 if the answer is still no. **Try now** asks
sooner. To make it less likely, the station rests for 30 to 90 seconds between two
videos from YouTube. Other sites aren't affected.

### A YouTube login

If YouTube keeps refusing, **YouTube login** under the queue lets the downloader sign
in. **Use a spare account, not your main one:** YouTube can suspend an account that
downloads, for a while or for good. A login doesn't always get round a refusal.

YouTube won't take a name and password from a downloader, only a *cookies.txt* file
from a browser that is signed in:

1. On a computer, add a "cookies.txt" export add-on to the browser, and allow it in
   private windows. An add-on like this can read your logins, so pick a well-known one.
2. Open a new private window and sign in to YouTube with the spare account.
3. In the same tab, go to `youtube.com/robots.txt`, then export the cookies for
   youtube.com.
4. Close the private window without pressing Sign out. Left open, it soon makes the
   saved login stop working.
5. Choose the file, or paste what is in it, and press **Save login**. Then delete the
   file: anyone who has it can use the account.

The login is kept on the station's machine, readable by the station alone. It goes only
to YouTube, and is never shown again, logged, or put in a settings backup, so after
moving to a new machine you put it in again. If YouTube ends it, the page says so and
downloads carry on without one. **Remove login** deletes it.

Downloading works the box hard. Leave big jobs for the small hours.

## Staged downloads

Everything in the staging folder, waiting to be sorted. Pick a folder for each file
and press **Move**, or select several and send them together. **Browse…** reaches any
folder, not just your sources.

---

Previous: [The media library](02-media-library.md) ·
Next: [The schedule](04-schedule.md)
