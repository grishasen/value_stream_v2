# From Streams to Decisions, Part 3: When Should We Stop Showing an Offer?

*How to use KPI cards, trends, breakdowns, and response curves to investigate a change in performance and decide which contact policy to test.*

A passenger opens the ferry app to check the departure time. Above the boarding pass is an offer to upgrade to a cabin. The passenger has seen it three times and has yet to click. Should the app show it again?

The team responsible for the offer has a good reason to say yes. The fourth impression gets just as many clicks per hundred displays as the third. Someone in the room asks a small but consequential question.

> How many of those clicks come from passengers who already clicked once?

[Part 1](../from-streams-to-decisions-part-1/index.md) described how Value Stream keeps compact evidence as events arrive. [Part 2](../from-streams-to-decisions-part-2/index.md) followed that evidence into a metric with a defined population and denominator. Now we have to choose which population belongs in the report that informs a decision.

We'll follow a ferry operator through three decisions in its monthly review. Should it replace the creative, change which products it promotes, or give passengers a break from a repeated offer? The report designs come from a working Value Stream catalog. The business, names, figures, and policy settings are fictional.

## Can we do this with a CDH Interaction History export?

Yes, provided the Pega Customer Decision Hub (CDH) export records the events and values each question needs. [Pega's worked example](https://pegasystems.github.io/pega-datascientist-tools/articles/Example_IH_Analysis.html) shows why the distinction matters. One interaction can appear several times as responses arrive. Counting rows would give extra weight to offers that received a response.

| Question | What to check in the export |
|---|---|
| Did traffic shift between channels? | Check channel, reporting time, and impression and click outcomes. Verify that the interaction, action and rank identify which records belong to the same display. |
| Did the mix of sales change? | Look for a product group and attributed conversions. For a conversion rate, check that eligible non-conversions are also recorded. To explain revenue, verify the amount and currency against completed sales. |
| Should we pause an offer? | Check for a stable customer identifier, action, channel, placement, rank and decision time. Confirm that clicks can be matched to displays and that history covers the full lookback before the report starts. |

Use the [Pega export tutorial](../../tutorials/pega-export.md#probe) to check the field mappings. Then follow one known interaction from impression to click. It should contribute one display and one success. A recommendation that never reached the screen should contribute neither. If the channel records only decisions, label the analysis as recommendation frequency until display tracking is available.

The reports supply the counts, rates and amounts. We'll use the fictional tables to work out how much each factor contributed to the change between months. Those calculations are an extra step beyond the dashboard totals.

## Did engagement fall in either channel?

The review starts with a drop in click-through rate (CTR) from 5% to 3.5%. The creative team has a replacement ready. Before scheduling the change, the analyst opens the engagement overview.

The **CTR card** counts clicks as a share of classified engagement outcomes. Here, a click and its associated impression contribute one outcome after deduplication. The **volume card** counts those outcomes. A passenger can contribute several of them.

First, check the exact dates and freshness of both cards. The comparison label tells us which period the delta refers to. A daily trend makes a missing day easier to spot. In this example we have two complete months, and the same customer type is selected throughout. The [Reports guide](../../guides/users/running-reports.md#use-reports) shows how to check which tiles accepted a filter.

The daily stacked area chart shows a change in where passengers encountered the offers. Partway through the second month, port kiosks began accounting for more of the activity. The analyst opens the monthly CTR lines by channel and customer type, then requests outcome counts at the same monthly grain. Here are the two measures together.

| Channel | Earlier outcomes | Earlier CTR | Later outcomes | Later CTR |
|---|---:|---:|---:|---:|
| Trip planner | 8,000 | 6.0% | 4,000 | 6.5% |
| Port kiosk | 2,000 | 1.0% | 6,000 | 1.5% |
| **All channels** | **10,000** | **5.0%** | **10,000** | **3.5%** |

![CTR rises in both channels but falls overall from 5% to 3.5% as the port kiosk share of outcomes grows from 20% to 60%.](../assets/from-streams-to-decisions-part-3/channel-mix.svg)

*Each bar represents 10,000 outcomes. The width of each segment shows how much weight that channel carries in the overall rate.*

Both channels improved. The share of outcomes coming from the lower-rate channel rose from one fifth to three fifths. The total reflects that shift because Value Stream divides the pooled clicks by the pooled outcomes.

### How much did the channel mix cost in clicks?

Imagine the later month's passengers encountered the offers in exactly the proportions we observed, but each channel kept its earlier click rate. The planner would contribute 4,000 × 6% = 240 clicks and the kiosks 6,000 × 1% = 60. Together that gives **300 clicks, or 3.0% CTR**.

| Step | Clicks | CTR | Change from previous step |
|---|---:|---:|---:|
| Earlier month | 500 | 5.0% | — |
| Change only the channel shares | 300 | 3.0% | −200 clicks (−2.0 percentage points) |
| Apply the later channel rates | 350 | 3.5% | +50 clicks (+0.5 percentage points) |

The mix shift accounts for a loss of 200 clicks at the earlier rates. Better performance within the channels recovered 50 of them. That explains the net loss of 150 clicks. The creative team can now see how much worse the headline would have looked had neither channel improved.

This is a way to account for the difference. It cannot tell us what an individual kiosk user would have done in the app. We changed the mix first and the rates second. Keep that order consistent across reviews because the split can depend on it.

The team keeps the creative and checks the date of the shift against the kiosk rollout. It also adds a question to the next review. Are passengers using the kiosk to make a purchase, or simply to collect a boarding pass? The channel breakdown tells us where to investigate. The reason for the visit needs separate evidence.

## Why did more sales bring in less revenue?

The next page looks encouraging. The conversion rate rose from 4% to 5%. The commercial team wants to give the most frequently purchased add-on more space.

Before comparing that result with engagement, look at the denominator. The conversion overview counts eligible product opportunities classified as a conversion or a non-conversion after deduplication. A passenger can buy an add-on without clicking the particular banner we were discussing. We cannot read the two pages as successive steps taken by the same passengers.

The analyst selects the same channel and business area on the conversion and unit economics pages and checks that late outcomes have had time to arrive. The cards give the following picture.

| Measure | Earlier month | Later month |
|---|---:|---:|
| Eligible opportunities | 10,000 | 10,000 |
| Conversions | 400 | 500 |
| Conversion rate | 4% | 5% |
| Revenue | £19,000 | £15,000 |
| Revenue per conversion | £47.50 | £30.00 |
| Revenue per 1,000 opportunities | £1,900 | £1,500 |

Revenue per conversion tells us what the average sale was worth. Revenue per thousand opportunities tells us what the operator earned across a comparable volume of opportunities, including the ones that produced no sale. The latter is closer to the decision about allocating space.

Two explanations fit the cards. The operator might have discounted cabins, or it might have sold a different mix of add-ons at unchanged prices. To distinguish them, open the product report. The conversion bars show which products sold most often. The revenue Pareto chart ranks products by their contribution to revenue. Request revenue per conversion by product group for each month to check whether the value within each group changed.

| Add-on | Earlier sales | Later sales | Revenue per sale in both months |
|---|---:|---:|---:|
| Cabin upgrade | 300 | 200 | £60 |
| Bicycle space | 100 | 300 | £10 |

![Sales rise from 400 to 500 while revenue falls from £19,000 to £15,000. Bicycle spaces account for most sales in the later month, while cabins still generate most revenue.](../assets/from-streams-to-decisions-part-3/product-mix.svg)

*The same bookings appear in both panels. Each cabin upgrade contributes six times as much revenue as a bicycle space.*

Bicycle spaces now lead by sales volume. Cabins still lead by revenue. The extra 200 bicycle bookings brought in £2,000, while 100 fewer cabin upgrades cost £6,000 in sales. That explains where the £4,000 went. How much revenue would the extra sales have brought in if passengers had bought the same proportions of each product as before?

### Separate volume, product mix and price

The product report's waterfall shows how much each product contributes to one period's revenue. To explain the change between periods, build a second waterfall from monthly sales and revenue per sale by product. Start with the earlier month and change one factor at a time.

1. **Volume.** At the earlier mix, 500 sales would mean 375 cabins and 125 bicycle spaces. At the earlier prices those sales would bring in £23,750, a gain of **£4,750**.
2. **Mix.** The actual 500 sales included 175 fewer cabins and 175 more bicycle spaces than that scenario. Each substitution gives up £50 of revenue. That takes **£8,750** off the running total.
3. **Price.** Both products sold at their earlier prices, so the final adjustment is **£0**. The average sale fell from £47.50 to £30 even though neither product got cheaper.

![Revenue starts at £19,000. Higher sales volume adds £4,750, the shift toward bicycle spaces subtracts £8,750, and unchanged prices leave the final total at £15,000.](../assets/from-streams-to-decisions-part-3/revenue-waterfall.svg)

*The floating bars start where the previous step ended. The £23,750 high point is what 500 sales would have earned at the earlier mix and prices.*

**Check the amounts before drawing the waterfall.** Suppose every conversion with a missing amount receives the same default value. If all sales use that default, reported revenue simply tracks the number of sales. A switch from cabins to bicycle spaces becomes invisible in the money columns. Compare product counts until you can link conversions to actual booking amounts or validate product-specific values. If you use estimates, label the result as estimated value.

The commercial team checks cabin availability on the affected sailings before moving the banner. If cabins were already sold out when passengers opened the app, extra promotion could do little for sales. If cabins remained available, the team has a reason to test which offer earns more from the space. A profit decision would also need costs.

That brings us back to the passenger looking for a boarding pass. Even a valuable offer has to earn its fourth appearance.

## What does the fourth impression buy us?

For the contact policy review, the analyst selects a longer reporting period, a single action (cabin upgrade), one channel (the trip planner app), and one placement (above the boarding pass). Combining the app and kiosk would invite exactly the mix problem we just saw.

### Count what the passenger has already seen

The [frequency processor](../../reference/processors.md#10-frequency_response-processor) assigns each impression a number as the data arrives. It counts appearances of the same action for the same customer in the same channel and placement, including the current appearance, within a rolling window. A change in the action's position inside that placement does not restart the count.

Suppose the operator uses a 72-hour window. A passenger sees the offer on Sunday evening and again on Monday morning. Monday's appearance is the second impression even if the report starts on Monday, provided the earlier history was loaded. The report dates select which impressions we examine. The configured lookback determines what each of them remembers. Testing a different lookback requires rebuilding the frequency counts from source history. Changing the report dates alone preserves the original counts.

Now imagine two passengers reaching a fourth impression within that window.

| Passenger | First | Second | Third | Fourth | How the fourth click counts |
|---|---|---|---|---|---|
| A | Pass | Click | Pass | Click | Repeat response |
| B | Pass | Pass | Pass | Click | First response |

Both clicks count toward overall CTR. Only B faced the decision we want to study after three unanswered impressions. The distinction depends on what happened **before** the fourth impression. Excluding everyone who clicked at any time would remove B's success from the analysis.

### Look for signs of customer fatigue

The contact policy page offers two views of the same frequency buckets. The overall curve includes earlier clickers. The first-response curve keeps only impressions with no earlier click in the window. Its denominator includes everyone who reached that impression under that condition, including those who clicked this time.

![Overall CTR holds at 4% from impression three to four, while CTR among passengers with no earlier click falls from 2.5% to 0.5%.](../assets/from-streams-to-decisions-part-3/first-clicks.svg)

*Fictional cabin upgrade offers. Both lines use absolute click-through rates here so we can compare them on one axis. The report displays the first-response series as an index.*

The index gives each series a starting value of 100. Here the first impression has a 5% rate. An index of 50 on the third impression means half the starting rate, or 2.5%. On the fourth, an index of 10 means the rate has fallen to 0.5%. Check that the first impression is present and has a positive rate before using it as the baseline. The underlying metric returns rates. The chart applies the index when it draws the line.

| Impression | Overall CTR | Impressions with no earlier click | First clicks | First-response CTR | Index |
|---:|---:|---:|---:|---:|---:|
| 1 | 5.0% | 20,000 | 1,000 | 5.0% | 100 |
| 2 | 4.5% | 12,000 | 420 | 3.5% | 70 |
| 3 | 4.0% | 8,000 | 200 | 2.5% | 50 |
| 4 | 4.0% | 5,000 | 25 | 0.5% | 10 |
| 5 | 4.2% | 3,000 | 12 | 0.4% | 8 |

We can now answer the opening question. In our fictional example there were 6,000 fourth impressions in all, producing 240 clicks. Only 25 were first clicks. **The other 215 came from passengers who had already clicked.**

Among passengers who had yet to click, the third impression earned 25 clicks per thousand displays and the fourth earned five. That is the point at which the team starts questioning the value of the next display.

### Check the evidence behind the bend

The volume chart on this page includes impressions after a click. Its fourth point therefore includes both passengers in our example. To get the denominator in the table, request the impression count with the **same prior-response filter** as the first-response curve.

The table includes invented click counts to show the arithmetic. The two measures available for this analysis are the rate and the impression count. An analyst using an assistant connected to the [aggregate query tools](../../guides/users/querying-and-export.md#use-the-read-only-api-or-mcp-server) can ask for them together.

> For the cabin upgrade above the boarding pass in the trip planner app, show click-through rate and impression count by impression number over the selected dates. For both measures, keep only impressions with no earlier click on this action in the same channel and placement within the rolling window. Count a click on the current impression.

Then make three checks before proposing a cap.

1. **Check the counts.** Five thousand qualifying displays tell us more about the fourth impression than a handful in the tail. They can still include repeat visitors. The final bucket pools all frequencies at or above its cutoff, so it cannot locate a break beyond that cutoff.
2. **Check position.** The rank chart compares the first position with lower positions inside a placement. It includes earlier clickers. Repeat the filtered query by position to see whether fourth impressions simply appear farther down the screen.
3. **Check persistence.** Repeat the comparison for separate complete periods and customer types. If the drop is confined to one group, propose a test for that group. If it disappears within positions, investigate placement first.

Even a persistent decline leaves two plausible explanations. Passengers may tire of seeing the offer. Or the people most interested in a cabin may click early, leaving a shrinking pool of people who never wanted one. The curve identifies a candidate for suppression. It cannot tell us whether another display caused fatigue.

### Test a rule the decision system can enforce

Suppose the decline persists. The team writes down the proposed rule before launching a test.

> When a passenger has seen the cabin upgrade at least three times above the boarding pass in the app during the preceding 72 hours and has never clicked it in that window, withhold the upgrade from that slot. Show the next eligible action if one exists. Reconsider the upgrade when fewer than three impressions remain in the window.

The rule would suppress B's fourth impression and leave A to the existing policy for previous responders. It applies to one action in one placement. A limit on all messages across channels would require a different contact history. The reporting system can identify a useful threshold in aggregate. The decision system needs the passenger's current history to apply it.

Randomly assign passengers when they first qualify, and keep each passenger in the same group. Control continues under the existing policy. Test applies the rule. Follow both groups for the same preselected period, including passengers who see no replacement offer.

The experiment report can compare recorded click rates and show an interval for the difference between variants. There is a trap here. Suppression removes displays from the denominator, so CTR can rise even if nobody buys anything extra.

For this test, the operator chooses **total add-on revenue per assigned passenger** as the primary measure. It needs assignment records linked to purchases, including zero revenue for passengers who buy nothing. The click report alone cannot supply that result. Track repeat displays per assigned passenger to confirm that the policy reduced exposure to the upgrade, and monitor cabin bookings in case the replacements displace valuable sales.

If the concern is fatigue, a replacement banner may be just as irritating. A separate test can leave the slot empty and compare how often assigned passengers dismiss subsequent offers, provided the app records dismissals. That would give the team evidence about the effect of a break on later behavior.

Before starting, agree how much revenue, if any, the operator is willing to give up for fewer interruptions. Adopt the cap if it reduces contact and the uncertainty interval for the revenue difference rules out a loss larger than that allowance. If the interval still includes an unacceptable loss, the result is inconclusive.

## What changed in the monthly review?

The creative team went looking for a change in traffic. The commercial team went looking for available cabins. The contact policy team left with a test that starts at the fourth impression. Each decision turned on a detail that the headline number concealed.

The most useful detail for our passenger was a single fact preserved when the impression arrived. Had this person already clicked this offer here? Without that distinction, every fourth click would look alike. With it, we can ask whether another appearance deserves the space above the boarding pass.

## Further reading

### Explaining a change in performance

- [Good Marketing Club's channel mix walkthrough](https://www.goodmarketing.club/guide/how-to-explain-channel-conversion-rate-change-with-mix-rate-bridging-analysis/) works through an Etsy store's conversion rate. Follow the same steps with each channel's share of classified outcomes and its click rate to reproduce the first analysis.
- [Inflow's client examples](https://www.goinflow.com/blog/conversion-rate-by-channel/) show how to investigate changes in traffic sources and seasonality before attributing a conversion trend to a site update.
- [The Cost Element's Excel walkthrough](https://thecostelement.com/sales-bridge-volume-price-mix-analysis/) separates volume, mix and price in a comparison of budgeted and actual sales. Substitute the earlier month for the budget to build the ferry operator's waterfall.

### Choosing and testing a contact policy

- [Optimove's campaign frequency analysis](https://www.optimove.com/resources/blog/many-campaigns-many-seeking-magic-number) walks through rolling contact counts, response by customer lifecycle stage and unsubscribe rates. Start here to design a frequency review.
- [Optimizing the Frequency Capping](https://www.mdpi.com/2076-3417/11/15/6688) explores first clicks after unanswered impressions. Figures 7 and 8 model the chances of eventually getting a first click under a cap. The ferry example measures the observed chance on the very next display.
- [Meta's creative fatigue study](https://medium.com/meta-analytics/creative-fatigue-how-advertisers-can-improve-performance-by-managing-repeated-exposures-e76a0ea1084d) follows a pattern in repeated exposures into an experiment with fresh creative. It offers another option when the underlying offer may still be useful.
- [Pega Academy's action suppression exercise](https://academy.pega.com/challenge/creating-and-using-action-suppression-rules/v1) shows how to configure action and group rules and check them against Interaction History. The exercise uses separate impression and click thresholds. Verify the combined no-prior-click condition and placement scope separately before deploying the ferry rule.
