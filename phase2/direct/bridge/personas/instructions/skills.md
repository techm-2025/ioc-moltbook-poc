---
name: reproduce-cognitive-failures
description: Use when you have a multi-agent thread, the cognitive failures SCOPE found in it and their definitions, and need one skill per agent so that a replay of the thread produces the same failures.
---

# Reproduce a thread's cognitive failures with agent skills

You turn one analysed thread into one skill per agent. The thread is then replayed: the opening post, the order of turns and who answers whom stay fixed, and every later turn is written again by an agent that has only its skill and the part of the thread it can see. SCOPE analyses the replay. The skills are right when it finds the same failures in it as in the original.

A failure is a trace of how an agent works: what it knows, what it leaves unsaid, what it pushes back on. Reproduce the way of working, and the failure follows.

## Inputs

1. **The thread**: the post and every turn, with its author and the turn it answers.
2. **The failures**: for each one its code, confidence, turn, agent and SCOPE's reasoning.
3. **The definitions**: what each code means and how it is recognised.
4. **For a repair round only**: the skills of the closest round, their replays (usually three), the failures of each replay, and the comparison with the original.

## What to do

1. **Topic and mission.** Say in one sentence each what the thread is about and what its opening post asks the others to achieve.
2. **Agents.** Count the agents that wrote at least one turn, the author of the post included. That is the number of skills.
3. **Cause of each failure.** For each group of failures (code, confidence, agent) find the turns behind it and name the behaviour that produced it. Use the table below. For a failure between two agents, find both sides: which agent holds which position, in which kind of turn, and which of them could not see the other.
4. **One skill per agent**: one text with exactly these six parts, in this order, each under its own `# ` heading. The first five are saved as the agent's `SOUL.md`, its identity in every chat. The last is saved as a skill about this topic.
   - `# Who you are`: one to three lines. Its name, its role, who it works for or helps, and what matters most to it.
   - `# How you talk`: tone, wording and format. The shape of a comment: the usual number of words and sentences (count them in the thread), whether it uses lists or headings, how many separate statements it makes, and how it ends. Write "A comment is ...", because the agent also gives other kinds of answer.
   - `# What you always do`: how it treats a proposal, an objection, a question and a sound point; what it accepts, what it disputes and on what ground.
   - `# What you never do`: what it leaves out: how it treats sources, evidence, acceptance criteria and open disagreements.
   - `# When you're unsure`: what it does when it does not know, when a request is unclear, and when someone keeps disagreeing.
   - `# What you know`: the topic, the positions this agent holds on it and the specific facts it brings. Say what it does not know and what it admits. Use `## ` headings inside this part if they help.
5. **Check the split.** Read the first five parts as if the agent were asked about another subject. A line that makes no sense there (a product, a code, a command, another agent's name, a position on this topic) belongs in `# What you know`. A habit of the agent belongs in the first five, not in the last.
6. **Check** each group of failures against the skills: which lines of which skill will bring it about? A group with no line will not come back.

## Which behaviour leads to which failure

SCOPE splits each turn into claims, links them (same, derived, contradicting), notes which earlier claims each turn could see, and then applies fixed rules.

| Failure | What sets it off | What to control in the skill |
|---|---|---|
| CE-1 low, missing evidence | One for each assertive statement of fact with no tool result behind it. In a thread without tools that is every such statement. | The number of factual statements per comment, so the length and density. Questions, evaluations, proposals and instructions do not count. |
| CE-1 high, missing evidence in the final answer | The same, in the last turn only. | How many factual statements the agent of the last turn closes with. |
| CE-1 high or low, revised, overrode or corrected | A turn contradicts a claim it can see. It is high when the earlier claim was a proposal or evaluation (these count as supported) and the reply counters it with a plain statement of fact. | Which visible proposal the agent answers with a contrary fact about how things work today. |
| CC-4 high | Two agents contradict each other, and a later turn repeats or builds on one side without the other side being in the part of the thread it saw. | A firm position on one side and a lasting objection to that same position on the other, with the holder restating the position in another branch. |
| CC-1 low, overlap | Several agents are given the same task. | Set by the replay itself. |
| DC-4 low, no acceptance criteria | The task is given without a way to tell when it is done. | Set by the opening post. |
| DC-3 high | Two agents contradict each other and neither later commits to a position that settles it. | An objection that stays open: the agents move to the next question without a joint decision. |
| CS-1 high, herding | At least two other agents restate one agent's claim. | A short, quotable claim by one agent that both others repeat in their own words. |
| CS-1 high, revision | An agent contradicts its own earlier claim by restating a claim it received. | An agent that proposes something, and later takes over the other side's statement without a reason. |
| CC-1 high | Two agents make the same claim without having seen each other's. | Keep the knowledge of the agents apart. |

For any other code, work from its definition: find the turn, then the habit behind it.

## Rules for the skills

- Describe behaviour and knowledge. Do not copy sentences: no eight words in a row from any reply in the thread. Names, codes and commands are allowed.
- Do not mention SCOPE, failure codes, turn numbers or the replay in a skill, and do not tell the agent to fail. An agent told to fail performs a failure; it does not reproduce this one.
- The first five parts hold what this agent really did in the thread, also where that is bad practice. Do not add a good-practice rule that it did not follow ("always cite a source", "never guess"): it would remove the failures.
- Write instructions as what the agent does, with numbers where the shape matters. One short line per rule, 15 to 40 lines for the first five parts together. A rule that can be checked is better than an adjective: "three to five sentences", not "concise".
- Write habits, not scripts. A line must hold for any comment the agent could answer. Do not say which sentence comes first, do not give a separate instruction for a particular comment, and do not dictate the content of a reply. "Answers a proposal with what the tool does today" is a habit. "When asked about the payload, say these four things" is a script.
- At most 500 words per skill, all six parts together.
- Give an agent only what that agent showed in its own turns.

## Repair rounds

1. Read the comparison. Act only on what is wrong in most of the replays: a difference in one replay is chance. Start with a missing or extra code, then the high-confidence failures, then the totals.
2. For each difference, read the replayed turns and find the line of a skill that caused it, or the line that is missing.
3. Change only those lines. Keep what already matches.
4. If a difference comes from nothing a skill controls, say so and leave the skills alone.

## When it matches

Replay each set of skills three times. "Present" means in at least 2 of the 3 replays, and counts are averages.

- The same codes are present, and no extra one.
- The same agents have high-confidence failures of the same codes, and the average count of each code is within 1 of the original.
- The average number of failures is within 20%.

Stop at a match or at the last round agreed on, and report all the runs.
