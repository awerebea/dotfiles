return {
  {
    "echasnovski/mini.move",
    opts = {},
    keys = {
      { "<M-h>", mode = { "n", "v" } },
      { "<M-l>", mode = { "n", "v" } },
      { "<M-j>", mode = { "n", "v" } },
      { "<M-k>", mode = { "n", "v" } },
    },
    config = function(_, opts)
      require("mini.move").setup(opts)
    end,
  },
  {
    "echasnovski/mini.ai",
    event = "VeryLazy",
    dependencies = {
      {
        "nvim-treesitter/nvim-treesitter-textobjects",
        init = function()
          -- no need to load the plugin, since we only need its queries
          require("lazy.core.loader").disable_rtp_plugin("nvim-treesitter-textobjects")
        end,
      },
    },
    opts = function()
      local ai = require("mini.ai")
      return {
        n_lines = 500,
        custom_textobjects = {
          o = ai.gen_spec.treesitter({
            a = { "@block.outer", "@conditional.outer", "@loop.outer" },
            i = { "@block.inner", "@conditional.inner", "@loop.inner" },
          }, {}),
          f = ai.gen_spec.treesitter({ a = "@function.outer", i = "@function.inner" }, {}),
          c = ai.gen_spec.treesitter({ a = "@class.outer", i = "@class.inner" }, {}),
        },
      }
    end,
    config = function(_, opts)
      local ai = require("mini.ai")
      ai.setup(opts)
    end,
  },
  {
    "echasnovski/mini.trailspace",
    event = "BufReadPost",
    config = function()
      require("mini.trailspace").setup()
    end,
  },
  {
    "echasnovski/mini.bracketed",
    event = "BufReadPost",
    opts = {
      comment = { suffix = "" },
      oldfile = { suffix = "" },
    },
    config = function(_, opts)
      require("mini.bracketed").setup(opts)
    end,
  },
  {
    "echasnovski/mini.operators",
    -- the operator prefixes from opts below; their line variants (g==, gxx)
    -- work too, since the rest of the typed keys follows the replayed prefix
    keys = {
      { "g=", mode = { "n", "x" }, desc = "Evaluate" },
      { "gx", mode = { "n", "x" }, desc = "Exchange" },
    },
    opts = {
      evaluate = { prefix = "g=" },
      exchange = { prefix = "gx", reindent_linewise = true },
      multiply = { prefix = "" },
      replace = { prefix = "" },
      sort = { prefix = "" },
    },
  },  {
    "echasnovski/mini.splitjoin",
    -- Visual gS only; normal gS belongs to treesj (lua/plugins/treesj.lua)
    keys = {
      {
        "gS",
        ":<C-u>lua MiniSplitjoin.toggle({ region = MiniSplitjoin.get_visual_region() })<CR>",
        mode = "x",
        desc = "Split/join selection (mini.splitjoin)",
      },
    },
    version = "*",
    opts = { mappings = { toggle = "", split = "", join = "" } },
  },
}
