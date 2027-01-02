# 7. Branding and the Producer

What a channel looks like. **Presentation › Branding** has its name, logo and look;
**Presentation › Producer** is where cards are designed. Each channel has its own.

## Ready-made branding

![The seven ready-made stations](../../static/help/branding.jpg)

Seven made-up stations come with the software, for a channel with nothing of its own
yet:

| Brand | Suits | Look and sound |
|---|---|---|
| Coast | A bit of everything | A lighthouse, whose light becomes gold and blue waves, and a bright, brisk tune |
| Matinee | Films | The back row of a picture house, and a countdown to the picture |
| Whizzbang | Children's programmes | A 1985 computer game flown by a raspberry, and its bleeps |
| Limelight | Comedy, quizzes and variety | A wall of lamps, a bow tie, and a big brass band |
| Nightwave | Science fiction, cult and late nights | A striped sun over a neon plain, and synthesisers |
| PDNN | News round the clock | A turning globe, letters on slabs, and a tune with a deadline |
| PDSN | Sports news round the clock | The same globe in green at speed, a picture for each sport, and a tune with a drum roll |

Each has a logo, two idents with music, bumpers, a start-up, a closedown, a clock,
weather cards and a look for the trailers. PiDiffusion's star is in every logo.

1. Choose the channel you want to change, at the top of the page.
2. Pick a brand. Press **Ident**, **Into the break**, **Start-up music** and so on to
   see and hear each part first.
3. Tick **Give it … hours, adverts and mix of programmes too** if you want those.
4. Press **Put it on**.

To start a new channel from one, choose it in the first step of **Station › Channels ›
+ Add a channel**: its name, hours and adverts are filled in for you. See
[adding a channel](10-channels-output.md#adding-a-channel).

Type a station name to have the brand drawn with that name instead. The films are then
made on this box, which can take an hour or more.

If you rename the channel later, you're asked whether to draw its logo, idents,
cards and goodnight again with the new name. The brand card says so too, with a button, while
they still have the old one.

Your own designs and sequences stay in their lists, and the settings it changes are
copied first. The schedule and the test card are left alone.

### Their hours, adverts and programmes

| Brand | On the air | Adverts | Mostly |
|---|---|---|---|
| Coast | 6am to 1am | 7 minutes an hour, 2 breaks in an hour's programme | Drama, comedy, quizzes and children's |
| Matinee | 10am to 2am | 5 minutes an hour, only between films | Films, with a cartoon first at weekends |
| Whizzbang | 6am to 7pm | 4 minutes an hour, only between programmes | Cartoons and children's |
| Limelight | Noon to 1am | 7½ minutes an hour, 3 short breaks | Quizzes, comedy and variety |
| Nightwave | 5pm to 4am | 6 minutes an hour, 1 long break | Science fiction, crime and horror |
| PDNN | All day and night | 7 minutes an hour, 2 breaks in each half hour | News it makes itself: see [the news channel](16-news-channel.md) |
| PDSN | All day and night | 7 minutes an hour, 2 breaks in each half hour | Sports news it makes itself: see [the sports channel](16-news-channel.md#a-sports-channel) |

Films with no rating wait until 9pm on every channel, so for films in the daytime look
up their ratings first (**Library › Browse**). They are also in the list under **Programming › Format › Station preset**. They choose
by tag, so a kind of programme you have none of is filled with something else.

## Identity

The channel's **call sign** and **full name**. Cards, teletext, the guide and the
announcer all use them, so set these first.

The **station logo** here is the one cards use. The one in the corner of the picture
is separate, below.

## On-screen logo

The logo in the corner, also known as a DOG. It can be the call sign or a picture; a
transparent PNG looks best, and animated ones work.

| Setting | What it does |
|---|---|
| **Size, corner, transparency** | 0% transparency is solid |
| **Move up or down, left or right** | Fine placing from its corner. It moves on screen when you let go, and can't leave the picture |
| **When to show it** | All the time, or only at the start of each programme, then off or faint |
| **Hide it during closedown** | Takes it off from the goodnight until the start-up |
| **Show on all programmes**, **Fade in/out** | These mean converting each file, so leave them off without a reason |

It is never shown over adverts, idents or cards.

Beside a 4:3 programme it stands in the black border. With a curved screen it moves
inside the picture and bends with it.

## "Coming up next" banner

The strap that appears near the end of a programme. Set how long before the end, how
long it stays, which programmes or hours it's for, and how big its words are.
**🎨 Design a custom banner**
opens the Producer with the standard one to start from.

## Picture look

The kind of television set the channel is seen on: a 1980s colour set, 405-line black
and white, an American set with wandering tints, or Baird's thirty lines in neon
orange.

Choose a set, and the preview shows it on a test picture. Sliders change the lines,
curve, softness, glow, snow and flicker. Nothing reaches the channel until you press
**Use on this channel**, and it can be taken off at any time.

No file is altered. Files with 50 pictures a second get a lighter version by
themselves, because a Raspberry Pi has half the time to draw each one.

## Scrambled channel

An old satellite decoder losing its place: the picture cut into strips and slid sideways,
in the wrong colours, with static and a message. The programme runs on underneath, so
nothing is late or missed. Each choice is separate, each channel has its own, and all are
off to begin with.

| Choice | What it does |
|---|---|
| **When you switch to this channel** | Never, sometimes (about one time in three) or every time. Then the picture clears |
| **During its programmes** | Never, rarely, sometimes, often, or all the time |
| **How long it stays up** | From 2 to 30 seconds each time, give or take a little. 5 to begin with |
| **Sound meanwhile** | Muffled, hissing, or left alone |
| **Show a message** | Two lines of your own, such as CHANNEL SCRAMBLED |
| **Over the news and announcements too** | Otherwise those are always left clear |
| **Over the closedown too** | Otherwise nothing happens while the channel is closed for the night. Teletext pages get static and the message, as there is no picture under them to cut up |

**📡 Do it now, on the TV** scrambles whatever is on the television for that long, and
pressing it again clears it. The start-up, a standby and anything put on by hand are
never scrambled. It can be a [Quick button](09-live-control.md#quick-buttons) too.

## Listings times

Rounds times to five minutes, as printed listings did: 8.58 is billed as 9.00. A
second switch has the announcer and the cards say the rounded time too. Nothing airs
earlier or later.

## The Producer

**Presentation › Producer** designs cards. Choose a background, add text, pictures,
the logo, panels or a clock, and drag them into place. The preview is exactly what
will be shown.

### Words that fill themselves in

Text can contain codes such as `{title}`, `{time}` and `{station_name}`, along with
what's on next and the weather. They are filled in when the card airs. **Show all
codes** lists them.

### Pictures that fill themselves in

A picture can be a fixed file, or the poster of the programme being announced, a live
weather map or symbol, the station logo, or a window for a film to play in. A moving
GIF, WebP or PNG makes the whole card move.

### Using a card automatically

Under **Use automatically for**, tick what the card is for, and it takes the place of
the station's own version everywhere:

| Kind | Where it appears |
|---|---|
| Break card | "End of Part 1" and "Part 2" |
| Coming up next, later, tomorrow | Junctions |
| Weather and outlook | Weather cards |
| Clock | Before programmes |
| Test card | Everywhere a test card is shown |
| Start-up caption | Start of the day |
| Holder | "Please wait", while something is being prepared |
| Standby or breakdown | While the channel has nothing to show. See [Standby](05-junctions-continuity.md#standby-or-breakdown) |

Tick the same purpose on several cards and one is picked at random each time. With
nothing ticked, the card is only shown when you ask for it, from **On Air › Live** or
as a step in a sequence.

**🎬 Generate & Save** keeps it. **Your designs**, the first thing on the page, lists them
all, to preview, edit or delete.

### Fonts

Several come with the station, chosen for the period look. **📁 Import…** adds your
own.

---

Previous: [Adverts and breaks](06-adverts-breaks.md) ·
Next: [Teletext](08-teletext.md)
