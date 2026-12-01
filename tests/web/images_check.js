// End-to-end check for images shared into chat: a pasted image renders inside the sender's own turn, survives a
// reload through history replay, and degrades to a note once swept.
//
// Same harness as the other suites — real Connection → Chat pipeline driven
// by actual server message JSON through a stubbed WebSocket. Image requests
// are served a real PNG by the static server so <img> actually decodes.
const { chromium } = require('playwright-core');
const http = require('http');
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..', 'interface', 'web');

// Real fixtures at real sizes. A 1x1 pixel used to stand in here, which made
// every layout assertion meaningless the moment the CSS stopped stretching
// images to fill their container — a 1x1 renders 3px wide and passes any
// "is it under the cap" check trivially. WIDE is 1200x800 (an ordinary
// screenshot); TALL is 600x1800, to exercise the max-height that stops a long
// image pushing its own caption off-screen.
const PNG_WIDE = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAABLAAAAMgCAIAAAC8ggxVAAAPc0lEQVR42u3XMRHAIAAEwQdl6IgIaiRERip0RBouoGDXwM98' +
  'd2V8Pcl8/+z1jGbXrl27du3atWvXrl27dg/u1gAAAHAlQQgAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABA' +
  'EAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAA' +
  'gCAEAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQA' +
  'AEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQAAEAQAgAACEIXAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAg' +
  'BAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAgBAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAA' +
  'QQgAAIAgBAAAQBACAAAgCAEAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAA' +
  'gCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAACCEAAAAEEIAACAIAQA' +
  'AEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEI' +
  'AACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAIAgBAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAg' +
  'BAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAgBAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAABA' +
  'EAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAA' +
  'gCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQA' +
  'AEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEI' +
  'AACAIAQAAEAQAgAACEIAAAAEIQAAAIIQAAAAQQgAAIAgBAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAg' +
  'BAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAgBAAAQBACAAAgCAEAABCEAAAAghAAAABBCAAAgCAEAABA' +
  'EAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAA' +
  'gCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAEEIAACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQA' +
  'AEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAQBAC' +
  'AAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAgBAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAg' +
  'BAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABA' +
  'EAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAA' +
  'gCAEAAAQhC4AAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEI' +
  'AACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQAAEAQAgAACEIAAAAEIQAAAIIQAAAAQQgAAIAg' +
  'BAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAgBAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAA' +
  'QQgAAIAgBAAAQBACAAAgCAEAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAA' +
  'gCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAEEIAACAIAQA' +
  'AEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEI' +
  'AACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAIAgBAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAg' +
  'BAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAgBAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAA' +
  'QQgAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAA' +
  'gCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQA' +
  'AEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEI' +
  'AACAIAQAAEAQAgAAIAgBAAAEIQAAAIIQAAAAQQgAAIAgBAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAg' +
  'BAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAgBAAAQBACAAAgCAEAABCEAAAAghAAAABBCAAAgCAEAABA' +
  'EAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAA' +
  'gCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQA' +
  'AEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAQBAC' +
  'AAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAgBAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAg' +
  'BAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAACAIXQAAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAA' +
  'gCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAA' +
  'AABBCAAAgCAEAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEI' +
  'AACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQAAEAQAgAACEIAAAAEIQAAAIIQAAAAQQgAAIAg' +
  'BAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAgBAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAA' +
  'QQgAAIAgBAAAQBACAAAgCAEAABCEAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAA' +
  'gCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAEEIAACAIAQA' +
  'AEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEI' +
  'AACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAg' +
  'BAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAgBAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAA' +
  'QQgAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAA' +
  'gCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAAAhCAAAABCEAAACCEAAAAEEIAACAIAQA' +
  'AEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEIAACAIAQAAEAQAgAAIAgBAAAQhAAAAAhCAAAABCEAAACCEAAAAEEI' +
  'AACAIAQAAEAQAgAAIAgBAAAEIQAAAIIQAAAAQQgAAIAgBAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAg' +
  'BAAAQBACAAAgCAEAABCEAAAACEIAAAAEIQAAAIIQAAAAQQgAAIAgBAAAQBACAAAgCAEAABCEAAAACEIAAABBCAAAgCAEAABA' +
  'EAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAAgCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAAAAghAAAABBCAAA' +
  'gCAEAABAEAIAACAIAQAAEIQAAAAIQgAAAAQhAADAzRZ182C0DU/YzQAAAABJRU5ErkJggg==', 'base64');

const PNG_TALL = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAlgAAAcICAIAAABvsijbAAAVT0lEQVR42u3VMRHAIAAEwQ/KogMR1EiIjFTRgbRYoIKCXQM/' +
  '881d/W1Jvmdkrdpvu3bt2rVrd/tuCQAcTAgBEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIA' +
  'EEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIA' +
  'EEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAA' +
  'hBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAA' +
  'hBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQA' +
  'IQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQA' +
  'IQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQRACF0AgBACgBACgBACgBAC' +
  'gBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBAC' +
  'gBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACgBACIIQA' +
  'IIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQA' +
  'IIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQA' +
  'IIQAIIQAIIQACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEA' +
  'CCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEA' +
  'CCEACCEACCEACCEACCEACCEAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggA' +
  'QggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggA' +
  'QggAQggAQggAQggAQggAQggAQggAQggAQggAQgiAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKA' +
  'EAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKA' +
  'EAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAIghC4AQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgB' +
  'QAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgB' +
  'QAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBQAgBEEIAEEIAEEIAEEIAEEIAEEIAEEIA' +
  'EEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIA' +
  'EEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAhBAAhBAAhBAA' +
  'hBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAA' +
  'hBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAA' +
  'IQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQA' +
  'IQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQA' +
  'IQQAIQQAIQQAIQRACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFA' +
  'CAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFA' +
  'CAFACAFACAFACAFACAFACAFACAEQQhcAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQA' +
  'IIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQA' +
  'IIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEA' +
  'CCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEA' +
  'CCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEAQggAQggAQggAQggAQggAQggAQggAQggAQggA' +
  'QggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggA' +
  'QggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQgiAEAKAEAKAEAKAEAKAEAKAEAKA' +
  'EAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKA' +
  'EAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAIghAAghAAg' +
  'hAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAg' +
  'hAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAg' +
  'hAAIoQsAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIA' +
  'EEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIAEEIA' +
  'EEIAEEIAEEIAEEIAEEIAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAA' +
  'hBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAA' +
  'hBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQA' +
  'IQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQA' +
  'IQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQRACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFA' +
  'CAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFA' +
  'CAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAEQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQ' +
  'QgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQ' +
  'QgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgCE0AUACCEACCEACCEACCEA' +
  'CCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEA' +
  'CCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEACCEAQggA' +
  'QggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggA' +
  'QggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggA' +
  'QggAQggAQgiAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKA' +
  'EAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKA' +
  'EAKAEAKAEAKAEAKAEAKAEAIghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAg' +
  'hAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAghAAg' +
  'hAAghAAghAAghAAghAAghAAghAAghAAghAAghAAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAI' +
  'IQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAI' +
  'IQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQAIIQBC6AIAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAA' +
  'hBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAA' +
  'hBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAhBAAIQQAIQQAIQQAIQQAIQQAIQQAIQQA' +
  'IQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQA' +
  'IQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQQAIQRACAFACAFACAFA' +
  'CAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFA' +
  'CAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAFACAEQ' +
  'QgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQ' +
  'QgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQQgAQ' +
  'QgAQQgAQQgAQQgCEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACE' +
  'EACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACEEACE' +
  'EACEEACEEACEEACEEACEEACEEAAhdAEAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggA' +
  'QggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQggA' +
  'QggAQggAQggAQggAQggAQggAQggAQggAQggAQggAQgiAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKA' +
  'EAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKAEAKA' +
  'EAKAEAKAEAKAEAKAEAKAEALArB9PbzuERY2/wAAAAABJRU5ErkJggg==', 'base64');

// The /thumb route serves a real thumbnail at IMAGE_THUMB_EDGE, like the
// server does — serving full-size bytes there would hide any upscaling bug,
// since the browser would have plenty of pixels to work with either way.
const THUMB_WIDE = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAeAAAAFACAIAAADrqjgsAAADh0lEQVR42u3UMRHAIAAEwQdl6IiI1EhABhU6Ig0HlBmKXQM/' +
  '88WVPt8ka3z519ObXbt27do9qAHgSgININAACDSAQAMg0AACDYBAAyDQAAINgEADCDQAAg2AQAMINAACDSDQAAg0gEADINAA' +
  'CDSAQAMg0AACDYBAAyDQAAINgEADCDQAAg0g0AAINAACDSDQAAg0gEADINAACDSAQAMg0AACDYBAAwi0CwAEGgCBBhBoAAQa' +
  'QKABEGgABBpAoAEQaACBBkCgARBoAIEGQKABBBoAgQYQaAAEGgCBBhBoAAQaQKABEGgABBpAoAEQaACBBkCgAQQaAIEGQKAB' +
  'BBoAgQYQaAAEGgCBBhBoAAQaQKABEGgAgQZAoAEQaACBBkCgAQQaAIEGQKABBBoAgQYQaAAEGgCBBhBoAAQaQKABEGgAgQZA' +
  'oAEQaACBBkCgAQQaAIEGQKABBBoAgQYQaAAEGkCgARBoAAQaQKABEGgAgQZAoAEQaACBBkCgAQQaAIEGEGgABBoAgQYQaAAE' +
  'GkCgARBoAAQaQKABEGgAgQZAoAEQaACBBkCgAQQaAIEGEGgABBoAgQYQaAAEGkCgARBoAAQaQKABEGgAgQZAoAEEGgCBBkCg' +
  'AQQaAIEGEGgABBoAgQYQaAAEGkCgARBoAIEGQKABEGgAgQZAoAEEGgCBBkCgAQQaAIEGEGgABBoAgQYQaAAEGkCgARBoAIEG' +
  'QKABEGgAgQZAoAEEGgCBBkCgAQQaAIEGEGgABBpAoAEQaAAEGkCgARBoAIEGQKABEGgAgQZAoAEEGgCBBhBoAAQaAIEGEGgA' +
  'BBpAoAEQaAAEGkCgARBoAIEGQKABEGgAgQZAoAEEGgCBBhBoAAQaAIEGEGgABBpAoAEQaAAEGkCgARBoAIEGQKABBBoAgQZA' +
  'oAEEGgCBBhBoAAQaAIEGEGgABBpAoAEQaACBBkCgARBoAIEGQKABBBoAgQZAoAEEGgCBBhBoAAQaAIEGEGgABBpAoAEQaACB' +
  'BkCgARBoAIEGQKABBBoAgQZAoAEEGgCBBhBoAAQaQKABEGgABBpAoAEQaACBBkCgARBoAIEGQKABBBoAgQYQaAAEGgCBBhBo' +
  'AAQaQKABEGgABBpAoAEQaACBBkCgAQTaBQACDYBAAwg0AAININAACDQAAg0g0AAINIBAAyDQAAg0gEADINAAAg2AQAMINAAC' +
  'DcDZBq1nJvQfI0mIAAAAAElFTkSuQmCC', 'base64');

const THUMB_TALL = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAKAAAAHgCAIAAACtgvGiAAAC7ElEQVR42u3RMRHAIAAEwQdl6IgIaiRERip0RBoWqCiYPQM/' +
  '81vG15PM98/ZntHsHqhGVwcYsAALsAALsAALMGABFmABFmABFmDAAizAAizAAizAAgxYgAVYgAVYgAUYsAALsAALsAALMGAB' +
  'FmABFmABFmABBizAAizAAizAAgxYgAVYgAVYgAUYsAsAC7AAC7AAC7AAAxZgARZgARZgAQYswAIswAIswAIswIAFWIAFWIAF' +
  'WIABC7AAC7AAC7AAAxZgARZgARZgARZgwAIswAIswAIswIAFWIAFWIAFWIABC7AAC7AAC7AACzBgARZgARZgARZgwAIswAIs' +
  'wAIswAIMWIAFWIAFWIAFGLAAC7AAC7AACzBgARZgARZgARZgAQYswAIswAIswAIMWIAFWIAFWIAFGLAAC7AAC7AAC7AAAxZg' +
  'ARZgARZgAQYswAIswAIswAIswIAFWIAFWIAFWIABC7AAC7AAC7AAAxZgARZgARZgARZgwAIswAIswAIswIAFWIAFWIAFWIAB' +
  'C7AAC7AAC7AACzBgARZgARZgARZgwAIswAIswAIswAIMWIAFWIAFWIAFGLAAC7AAC7AACzBgARZgARZgARZgAQYswAIswAIs' +
  'wAIMWIAFWIAFWIAFGLAAC7AAC7AAC7AAAxZgARZgARZgAQYswAIswAIswAIM2AWABViABViABViAAQuwAAuwAAuwAAMWYAEW' +
  'YAEWYAEWYMACLMACLMACLMCABViABViABViAAQuwAAuwAAuwAAswYAEWYAEWYAEWYMACLMACLMACLMCABViABViABViABRiw' +
  'AAuwAAuwAAswYAEWYAEWYAEWYAEGLMACLMACLMACDFiABViABViABRiwAAuwAAuwAAuwAAMWYAEWYAEWYAEGLMACLMACLMAC' +
  'DFiABViABViABViAAQuwAAuwAAuwAAMWYAEWYAEWYAEWYMACLMACLMACLMCABViABViABViAAQuwAAuwAAuwdlvxERA0Bi4C' +
  'ggAAAABJRU5ErkJggg==', 'base64');

const server = http.createServer((req, res) => {
  let p = req.url.split('?')[0];
  if (p.startsWith('/api/images/')) {
    const tall = p.includes('tall');
    const thumb = p.endsWith('/thumb');
    res.writeHead(200, { 'Content-Type': 'image/png' });
    res.end(thumb ? (tall ? THUMB_TALL : THUMB_WIDE)
                  : (tall ? PNG_TALL : PNG_WIDE));
    return;
  }
  if (p === '/') p = '/index.html';
  p = p.replace(/^\/static\//, '/');
  const file = path.join(ROOT, p);
  if (!file.startsWith(ROOT) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) {
    res.writeHead(404); res.end(); return;
  }
  const types = { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript' };
  res.writeHead(200, { 'Content-Type': types[path.extname(file)] || 'application/octet-stream' });
  res.end(fs.readFileSync(file));
});

(async () => {
  await new Promise(r => server.listen(8935, r));
  const browser = await chromium.launch({ ...(process.env.CHROMIUM_PATH ? { executablePath: process.env.CHROMIUM_PATH } : {}) });
  const page = await browser.newPage({ viewport: { width: 1600, height: 900 } });
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.addInitScript(() => {
    window.marked = { setOptions: () => {}, parse: (t) => '<p>' + t + '</p>' };
    window.hljs = { getLanguage: () => null, highlight: () => ({value:''}), highlightAuto: () => ({value:''}), highlightElement: () => {} };
    window.WebSocket = class {
      constructor() { window.__ws = this; setTimeout(() => this.onopen && this.onopen(), 0); }
      send() {} close() {}
    };
    window.__recv = (obj) => window.__ws.onmessage({ data: JSON.stringify(obj) });
  });
  await page.goto('http://127.0.0.1:8935/', { waitUntil: 'load' });
  await page.waitForTimeout(300);

  const results = await page.evaluate(async () => {
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const out = {};
    const img = (token, extra) => Object.assign({
      token, url: '/api/images/' + token, thumb_url: '/api/images/' + token + '/thumb',
      width: 1200, height: 800, bytes: 91000, source_type: 'paste', expired: false,
    }, extra || {});

    // --- Live: a pasted image renders in the sender's own turn ---
    __recv({ type: 'user_message', text: 'why is this build failing?',
             from_user: 'alex', from_user_display: 'Alex',
             timestamp: new Date().toISOString(), private: false,
             image: img('tok_live') });
    await sleep(60);

    const userMsgs = document.querySelectorAll('.message.user');
    const live = userMsgs[userMsgs.length - 1];
    const liveLink = live.querySelector('.message-image');
    const liveImg = live.querySelector('.message-image img');
    out.live = {
      // The image belongs to the message, not to a card under it — no tool ran.
      insideMessageBody: !!live.querySelector('.message-body .message-image'),
      notACard: live.querySelectorAll('.tool-card').length === 0,
      thumbSrc: liveImg ? new URL(liveImg.src).pathname : null,
      fullHref: liveLink ? new URL(liveLink.href).pathname : null,
      opensInNewTab: liveLink ? liveLink.target === '_blank' : false,
      // rel=noopener on a target=_blank link
      safeRel: liveLink ? liveLink.rel.includes('noopener') : false,
      // The caption text still renders alongside the image.
      keepsText: live.querySelector('.message-body').textContent.includes('why is this build failing?'),
      // Dimensions reserved up front so replay doesn't reflow.
      reservesBox: liveImg ? (liveImg.getAttribute('width') === '1200') : false,
    };

    // Wait for the browser to actually fetch and decode it.
    await sleep(250);
    out.live.decoded = liveImg ? liveImg.naturalWidth > 0 : false;
    out.live.naturalWidth = liveImg ? liveImg.naturalWidth : -1;
    // Rendered modestly, not as the whole turn — and crucially never LARGER
    // than the bytes we actually fetched, which would be visible upscaling.
    const box = liveLink ? liveLink.getBoundingClientRect() : null;
    out.live.renderedWidth = box ? Math.round(box.width) : -1;
    out.live.renderedHeight = box ? Math.round(box.height) : -1;
    out.live.notUpscaled = liveImg
      ? Math.round(liveImg.getBoundingClientRect().width) <= liveImg.naturalWidth
      : false;

    // --- A message with no image is untouched ---
    __recv({ type: 'user_message', text: 'plain text turn',
             from_user: 'alex', from_user_display: 'Alex',
             timestamp: new Date().toISOString(), private: false });
    await sleep(40);
    const plain = document.querySelectorAll('.message.user');
    out.plain = {
      noImage: plain[plain.length - 1].querySelectorAll('.message-image').length === 0,
    };

    // --- History replay: images come back after a reload ---
    __recv({ type: 'history', messages: [
      { id: 11, role: 'user', text: 'here it is', timestamp: new Date().toISOString(),
        sender: 'Alex', input_type: 'image', image: img('tok_hist') },
      { id: 12, role: 'assistant', text: 'Your webpack alias is wrong.',
        timestamp: new Date().toISOString(), sender: 'Nova', model: 'claude-x' },
      { id: 13, role: 'user', text: 'and this older one', timestamp: new Date().toISOString(),
        sender: 'Alex', input_type: 'image',
        image: img('tok_gone', { expired: true }) },
      { id: 14, role: 'user', text: 'a very tall one', timestamp: new Date().toISOString(),
        sender: 'Alex', input_type: 'image',
        image: img('tok_tall', { width: 600, height: 1800 }) },
    ]});
    await sleep(200);

    const replayed = document.querySelector('.message[data-turn-id="h_11"]');
    const expiredMsg = document.querySelector('.message[data-turn-id="h_13"]');
    out.replay = {
      imageRestored: !!(replayed && replayed.querySelector('.message-image img')),
      restoredSrc: replayed ? new URL(replayed.querySelector('.message-image img').src).pathname : null,
      // The assistant reply must not pick up an image.
      assistantClean: document.querySelector('.message[data-turn-id="h_12"]')
        .querySelectorAll('.message-image').length === 0,
      // A swept image says so rather than showing a broken thumbnail.
      expiredShowsNote: !!(expiredMsg && expiredMsg.querySelector('.message-image-expired')),
      expiredHasNoImg: expiredMsg ? expiredMsg.querySelectorAll('.message-image img').length === 0 : false,
      expiredText: expiredMsg ? (expiredMsg.querySelector('.message-image-expired') || {}).textContent : '',
      // ...and keeps the words that went with it.
      expiredKeepsText: expiredMsg ? expiredMsg.textContent.includes('and this older one') : false,
    };

    // --- A hostile payload can't inject markup or redirect the <img> ---
    __recv({ type: 'user_message', text: 'look',
             from_user: 'alex', from_user_display: 'Alex',
             timestamp: new Date().toISOString(), private: false,
             image: img('"><script>window.__pwned=1<\/script>') });
    // A payload pointing somewhere other than our own image route.
    __recv({ type: 'user_message', text: 'and this',
             from_user: 'alex', from_user_display: 'Alex',
             timestamp: new Date().toISOString(), private: false,
             image: { token: 'x', url: 'https://evil.example/pixel.png',
                      thumb_url: 'https://evil.example/pixel.png',
                      expired: false } });
    __recv({ type: 'user_message', text: 'and this too',
             from_user: 'alex', from_user_display: 'Alex',
             timestamp: new Date().toISOString(), private: false,
             image: { token: 'x', url: 'javascript:window.__pwned=1',
                      thumb_url: 'javascript:window.__pwned=1',
                      expired: false } });
    await sleep(150);
    const msgs = document.querySelectorAll('.message.user');
    const hostile = msgs[msgs.length - 3];
    const offsite = msgs[msgs.length - 2];
    const jsUrl = msgs[msgs.length - 1];
    out.xss = {
      notPwned: !window.__pwned,
      noScriptEl: hostile.querySelectorAll('script').length === 0,
      // Rendered via DOM APIs, so the token is a string in an attribute and
      // never parsed as markup — the <a> exists and its href is inert.
      hostileHrefInert: hostile.querySelector('.message-image')
        .getAttribute('href').includes('<script>'),
      // Anything not pointing at our own route renders nothing at all.
      offsiteRejected: offsite.querySelectorAll('.message-image').length === 0,
      jsUrlRejected: jsUrl.querySelectorAll('.message-image').length === 0,
      // The words still arrive even when the image is refused.
      offsiteKeepsText: offsite.textContent.includes('and this'),
    };

    // A tall image must be height-capped, or it pushes its own caption out
    // of view: the transcript scrolls to the bottom before the image loads.
    const tallMsg = document.querySelector('.message[data-turn-id="h_14"]');
    const tallImg = tallMsg ? tallMsg.querySelector('.message-image img') : null;
    out.tall = {
      present: !!tallImg,
      height: tallImg ? Math.round(tallImg.getBoundingClientRect().height) : -1,
      naturalHeight: tallImg ? tallImg.naturalHeight : -1,
    };

    // --- No horizontal overflow from a wide image ---
    out.noOverflow = document.documentElement.scrollWidth <= window.innerWidth;

    return out;
  });

  console.log(JSON.stringify(results, null, 2));
  console.log('pageerrors:', errors.length ? errors : 'none');
  await page.screenshot({ path: path.join(__dirname, 'images_after.png'), fullPage: false });
  await browser.close();
  server.close();

  const L = results.live, R = results.replay, X = results.xss;
  const pass =
    L.insideMessageBody && L.notACard && L.opensInNewTab && L.safeRel &&
    L.thumbSrc === '/api/images/tok_live/thumb' &&
    L.fullHref === '/api/images/tok_live' &&
    L.keepsText && L.reservesBox && L.decoded &&
    L.naturalWidth === 480 && L.notUpscaled &&
    L.renderedWidth > 100 && L.renderedWidth <= 482 &&
    results.plain.noImage &&
    R.imageRestored && R.restoredSrc === '/api/images/tok_hist/thumb' &&
    R.assistantClean && R.expiredShowsNote && R.expiredHasNoImg &&
    R.expiredText.includes('expired') && R.expiredKeepsText &&
    results.tall.present && results.tall.naturalHeight === 480 &&
    results.tall.height <= 420 &&
    X.notPwned && X.noScriptEl && X.hostileHrefInert &&
    X.offsiteRejected && X.jsUrlRejected && X.offsiteKeepsText &&
    results.noOverflow &&
    errors.length === 0;
  console.log(pass ? 'IMAGES_E2E_OK' : 'IMAGES_E2E_FAIL');
  process.exit(pass ? 0 : 1);
})().catch(e => { console.error(e); process.exit(1); });
