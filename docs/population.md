# How the dashboard counts the people in a fire district

Every department page shows **Population in its district**: how many people the 2020 Census counted
inside the area the department drew as its jurisdiction in NERIS. This page explains where that number
comes from, how it's worked out, and where it can mislead, using real districts in Ulster County, New
York as examples.

## Two different population figures

A department page can show two population numbers, and they usually don't match:

| Figure | Where it comes from | Esopus Fire Department |
|---|---|---|
| **Population protected** | Typed in by the department in its own NERIS profile. The dashboard shows it as given. | 2,500 |
| **Population in its district** | Counted by this dashboard from 2020 Census blocks inside the district boundary the department drew in NERIS. | 2,089 people, 795 housing units |

The department's figure may be an estimate, may include summer residents or visitors, or may be
out of date. The dashboard's figure is a count of where people lived on Census Day (April 1, 2020), so
it can be checked, and it is counted the same way for every department.

## What a census block is

The Census Bureau divides the whole country into **census blocks**, the smallest areas it publishes
counts for. A block is bounded by visible features such as roads, streams and railroads, and by
town and county lines. In a village a block can be a single city block. Out in the country it can be
several square miles of woods with a few houses along one road. Some blocks are only water (the Hudson
River is cut into blocks too) and have no residents.

For every block, the 2020 Census publishes:

- **POP100**: the number of people living there
- **HU100**: the number of housing units (houses, apartments, mobile homes), occupied or not
- **INTPTLAT / INTPTLON**: the block's *internal point*, a latitude and longitude the Census Bureau
  picked inside the block, at or near its middle (for an oddly shaped block it's moved so that it
  still falls inside)
- the block's outline, its land area and its water area

The Esopus district contains 51 blocks. Typical sizes:

| | Smallest | Typical (median) | Largest |
|---|---|---|---|
| Land area | 0.002 km² (half an acre) | 0.48 km² (about 120 acres) | 7.3 km² (2.8 sq mi) |
| People | 0 | 17 | 422 |

12 of the 51 have no residents. 4 of those are only water: strips of the Hudson.

## The rule: a block counts if its internal point is inside

The dashboard doesn't split blocks. For each block it asks one question: **is the block's internal
point inside the district boundary?**

- **Yes:** all of the block's people and housing units count toward the district.
- **No:** none of them do.

The district's figure is the sum over all the blocks that count. Here is Esopus. Orange blocks count;
gray ones don't. The dots are internal points of blocks with people in them.

![Census blocks in and around the Esopus fire district](images/population-esopus.svg)

Adding up the 51 orange blocks gives **2,089 people**, the number on the Esopus page.

### Blocks on the boundary

Most blocks are entirely inside or entirely outside the district. The ones that matter are the
**23 blocks the boundary cuts through**. Two of them sit side by side at the north end of the district,
near Port Ewen:

![Close-up of the north end of the Esopus district](images/population-esopus-north.svg)

| Block | People | Housing units | Share of its area inside the district | Internal point | Counted? |
|---|---|---|---|---|---|
| 361119526001001 | 422 | 109 | 91% | inside | **yes, all 422** |
| 361119526001003 | 406 | 252 | 31% | outside | **no, none** |

Block 1001 is almost all inside, so counting all of it is close to right. Block 1003 is the
biggest single difference in Esopus: about a third of it lies inside the district, but its internal
point doesn't, so none of its 406 people count.

### How much difference does the rule make?

Another way would be to split each boundary block by area: count 31% of block 1003's people, 91%
of block 1001's, and so on. For Esopus that gives about **2,211** people instead of 2,089, about 6%
more:

| | People |
|---|---|
| Counted with the internal-point rule | 2,089 |
| Counted, but living in the part of a block that's outside (estimated by area) | about −88 |
| Not counted, but living in the part of a block that's inside (estimated by area) | about +210 |
| Split by area instead | about 2,211 |

Splitting by area isn't more accurate, though. It assumes people are spread evenly across a block,
and they aren't: in a 3 km² rural block the houses are along the road, which may lie entirely on one side of
the boundary. The internal-point rule never guesses where people live inside a block. It's simple,
anyone can repeat it, and on a district of this size the two methods differ by a few percent. On a
small district, or one whose boundary runs through the middle of a village, the difference can be larger.

### Housing units in blocks with no residents

The dashboard downloads only blocks with at least one resident. So a block that has housing units but
no one living in them on Census Day, such as a block of empty or seasonal homes, adds nothing to the
housing-unit count. In Esopus that's one housing unit (796 counted for this page, 795 on the department page). In an
area full of summer homes it could be many more.

## Overlapping districts

Departments draw their own boundaries in NERIS, and neighbors' drawings don't always agree. When
two districts overlap, a block whose internal point is in the overlap counts **for both**, so adding up
neighboring districts' figures can count the same people twice.

In Dutchess County, the Arlington Fire District and the LaGrange Fire District each drew a district
that takes in part of the Town of LaGrange, and their drawings overlap by about 50 km². The 104
populated blocks in the overlap, all in the Town of LaGrange, have 9,704 people, and both departments'
figures include them:

| | People in the district |
|---|---|
| Arlington Fire District | 44,367 |
| LaGrange Fire District | 27,049 |
| Added together | 71,416 |
| Counted by both (the overlap) | 9,704 |
| Different people actually living in the two districts | 61,712 |

The dashboard can't tell which drawing is right there, or whether the two departments really do share
that area (some neighbors answer calls in each other's districts), so it counts the overlap for both.
Town and county figures can't double-count like this: census blocks fit exactly inside towns and
counties.

## Drawing errors, and how the dashboard handles them

The count is only as good as the drawing, and some drawings are plainly wrong. The dashboard deals
with two kinds.

### Pieces far from the district

A real fire district can have a piece apart from the rest, but only a nearby one: a stretch of
interstate the department answers calls on, the other bank of a river, or a neighborhood cut off by a
town line. Those are a few miles away at most.

Some NERIS drawings also have pieces at the other end of the state. These are mistakes made while
drawing (for example a shape copied in from somewhere else), not areas the department covers. In
December 2026, 56 of New York's 1,605 drawings had a piece more than 10 km (about 6 miles) from the rest
of the district, and 51 of those pieces were more than 25 km away.

The Roosevelt Fire District in the Town of Hyde Park, Dutchess County, is one. Its district is along the
Hudson in Hyde Park, but the drawing it submitted to NERIS also includes a 70 km² shape near Watkins
Glen, 249 km away, and a 2.4 km² shape on Long Island, 97 km away. Roosevelt doesn't protect either
place. Taken as drawn, the shapes added 5,290 people who live nowhere near Hyde Park (26,311 instead
of 21,021), and the map zoomed out to cover half the state.

So at each refresh the dashboard finds the piece of a drawing nearest the department's stations and
headquarters, keeps it and any other piece within 10 km of it, and leaves the rest out of the map and
the population count. The department page lists what was left out, how big it is, and where, so the
department can fix its drawing in NERIS.

### Drawings known to be wrong

Some errors can't be spotted automatically: a drawing in the right place that covers the wrong area,
for example a company that protects a single property but drew most of its town. Those are found by
people who know the area.

When one is reported, it's listed in the dashboard's
[corrections file](../firedash/corrections.json) with a note explaining why. A listed drawing isn't
used at all: no district on the map, no district population and no town coverage from it, and the
department page shows the note instead. An entry should be removed once the department fixes its
drawing in NERIS. The real fix is always there: departments can update their jurisdiction in
NERIS themselves.

## The district and its town

A fire district rarely matches a town. The Esopus district covers 44% of the Town of Esopus's land
but only 2,089 of its 9,548 people (22%). Much of the town's population lives in hamlets such as Port
Ewen that are covered by the other departments based in the town (Port Ewen, Connelly, Saint Remy
and Rifton). The town page lists every
department that covers part of the town.

## Earlier censuses

The "People in its district" chart also shows 2000 and 2010. These use those censuses' own blocks
(block lines change from one census to the next), counted with the same rule against **today's**
NERIS boundary. For Esopus:

| Census | People in today's district area |
|---|---|
| 2000 | 1,704 |
| 2010 | 1,752 |
| 2020 | 2,089 |

So the chart shows how many people have lived in the area the district covers *now*. It isn't
what the district covered in 2000, since its boundary may have been different then. NERIS keeps only
the current boundary. The 2000 and 2010 counts are redone every 90 days, so they follow any change
a department makes to its drawing. The 2020 count is redone at every nightly refresh.

Towns and districts have no 1980 or 1990 figures, because TIGERweb doesn't publish blocks with counts
for those years. County and state pages use the Census's published totals back to 1980.

## Check a number yourself

Every input is public:

1. **The boundary:** the department's jurisdiction on the
   [NERIS department page](https://neris.fsri.org/departments/FD36111598) (Esopus's NERIS ID is
   FD36111598).
2. **The blocks:** the Census Bureau's
   [TIGERweb 2020 block layer](https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Tracts_Blocks/MapServer/2).
   This query returns block 1001's counts and internal point:
   [GEOID = 361119526001001](https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Tracts_Blocks/MapServer/2/query?where=GEOID%3D%27361119526001001%27&outFields=GEOID,POP100,HU100,INTPTLAT,INTPTLON&returnGeometry=false&f=html).
   The first 2 digits of a block number are the state (36, New York), the next 3 the county (111,
   Ulster), then 6 for the census tract and 4 for the block.
3. **The rule:** a block counts if its INTPTLAT/INTPTLON point falls inside the boundary. Sum POP100
   and HU100 over the blocks that count.

The code is `coverage()` in [firedash/store.py](../firedash/store.py) (it calls `geo.containing()`
in [firedash/geo.py](../firedash/geo.py)); the blocks are fetched by `blocks()` in
[firedash/sources.py](../firedash/sources.py). The NERIS boundary is downloaded simplified to about
20 m, so a block whose internal point lies within about 20 m of the line can occasionally land on the
other side.

## Limits

- **Only as good as the boundary.** If a department drew its district roughly, or left part of its
  area out, the count follows the drawing (apart from the corrections above). The map on the department page shows what was drawn.
- **People where they live.** The census counts residents at home. Commuters, students away at
  school, summer residents, campers and visitors aren't in it, though they may be a big part of a
  department's calls.
- **2020, not today.** The figure is the 2020 count, not an estimate for this year. Places that have
  grown or shrunk since will be off.
- **No district drawn, no count.** A department that hasn't drawn its jurisdiction in NERIS shows "No
  jurisdiction boundary in NERIS to count from" instead of a number.

*Example figures are from the 2020, 2010 and 2000 Census and the NERIS boundaries as of December 2026.*
