"""What the voice is given to read, against what a person would say."""
from __future__ import annotations

import pytest

from server.speakable import speakable

SPOKEN = [
    # money
    ("It costs $5.50.", "It costs 5 dollars and 50 cents."),
    ("That's $1,200.", "That's 1,200 dollars."),
    ("It's $1.", "It's 1 dollar."),
    ("Only $0.99!", "Only 99 cents!"),
    ("About $3.5 million", "About 3.5 million dollars"),
    ("It's $20-30 a ticket.", "It's 20 to 30 dollars a ticket."),
    ("It's $20\u2013$30.", "It's 20 to 30 dollars."),
    ("Netflix is $15.49/month.", "Netflix is 15 dollars and 49 cents per month."),
    ("Gas is $3.459.", "Gas is 3.459 dollars."),
    ("It is \u20ac10.", "It is 10 euros."),
    # temperature and weather
    ("It's 28\u00b0F outside.", "It's 28 degrees outside."),
    ("High of 36\u00b0, low of 19\u00b0.", "High of 36 degrees, low of 19 degrees."),
    ("It's 1\u00b0.", "It's 1 degree."),
    ("Water boils at 100\u00b0C.", "Water boils at 100 degrees Celsius."),
    ("Between 25-30\u00b0F tonight", "Between 25 to 30 degrees tonight"),
    ("Wind 12 mph.", "Wind 12 miles per hour."),
    # cooking
    ("Bake at 350\u00b0F for 25-30 min.", "Bake at 350 degrees for 25 to 30 minutes."),
    ("Add 1/2 cup flour and 1 1/2 tsp salt.", "Add one half cup flour and 1 and a half teaspoons salt."),
    ("Use \u00be cup and 2\u00bd lbs.", "Use three quarters cup and 2 and a half pounds."),
    ("1/4 tsp pepper", "one quarter teaspoon pepper"),
    ("6 lbs 4 oz", "6 pounds 4 ounces"),
    # computers
    ("11.2 GB of 12 GB used", "11.2 gigabytes of 12 gigabytes used"),
    ("Copying at 110 MB/s", "Copying at 110 megabytes per second"),
    # numbers that belong together
    ("Call 202-555-0134.", "Call 2 0 2, 5 5 5, 0 1 3 4."),
    ("Call (202) 555-0134 now", "Call 2 0 2, 5 5 5, 0 1 3 4 now"),
    ("On 2026-12-24.", "On December 24, 2026."),
    ("They won 24-17.", "They won 24 to 17."),
    ("Rated 8.5/10.", "Rated 8.5 out of 10."),
    ("Open 24/7.", "Open 24 7."),
    ("10ft x 12ft", "10 feet by 12 feet"),
    ("3x faster", "3 times faster"),
    # times and years
    ("Meet at 10:30 AM.", "Meet at 10 30 AM."),
    ("Leave at 7:05pm.", "Leave at 7 oh 5 PM."),
    ("It's 6:00 PM.", "It's 6 PM."),
    ("Dinner is at 6:00.", "Dinner is at 6 o'clock."),
    ("Sunset is at 5:03 p.m. Tomorrow is clear.", "Sunset is at 5 oh 3 PM. Tomorrow is clear."),
    ("Released in 1999.", "Released in 19 99."),
    ("July 4, 1776", "July 4, 17 76"),
    ("in 1905 and in 1900", "in 19 oh 5 and in 19 hundred"),
    # addresses and links
    ("See https://www.example.com/a?b=1 for more.", "See example dot com for more."),
    ("Try espn.com.", "Try espn dot com."),
    ("Jellyfin is at 192.168.50.20", "Jellyfin is at 192 dot 168 dot 50 dot 20"),
    ("Take I-80 to 500 S.", "Take I 80 to 500 South."),
    ("Turn left on Main St.", "Turn left on Main Street."),
    ("Drive to St. Louis", "Drive to Saint Louis"),
    # shorthand
    ("Dr. Smith is ~20 miles away", "Doctor Smith is about 20 miles away"),
    ("Jazz vs. Lakers", "Jazz versus Lakers"),
    ("music by AC/DC", "music by AC DC"),
    ("You're #1", "You're number 1"),
]  # fmt: skip

UNCHANGED = [
    "On it.", "Timer set.", "Sorry, I didn't catch that.", "It's 50% off.", "The GPU is idle.", "You have 2 timers running.",
    "In 1500 meters, turn right.", "He ran 1500 meters.", "Version 3.0 is out.", "It was the 2nd of 3.", "In 2026 it changes.", "-5 outside",
    "A well-known 5-star hotel.", "I'm 6 in line.", "Plan B is ready.", "Turn on the lights in the St room", "The score is 3 to 2.", "5G is on.",
]  # fmt: skip


@pytest.mark.parametrize(("written", "spoken"), SPOKEN)
def test_written_form_is_read_naturally(written: str, spoken: str) -> None:
    assert speakable(written) == spoken


@pytest.mark.parametrize("text", UNCHANGED)
def test_ordinary_sentences_are_left_alone(text: str) -> None:
    assert speakable(text) == text


@pytest.mark.parametrize("written", [pair[0] for pair in SPOKEN])
def test_running_it_twice_changes_nothing_more(written: str) -> None:
    once = speakable(written)
    assert speakable(once) == once
