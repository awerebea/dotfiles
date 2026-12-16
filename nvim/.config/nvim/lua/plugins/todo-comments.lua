return {
  "folke/todo-comments.nvim",
  event = "BufReadPost",
  cmd = { "TodoTrouble", "TodoTelescope" },
  -- stylua: ignore
  keys = {
    { "<leader>]t", function() require("todo-comments").jump_next() end, desc = "Next todo comment" },
    { "<leader>[t", function() require("todo-comments").jump_prev() end, desc = "Previous todo comment" },
    { "<leader>cT", "<cmd>TodoTrouble<CR>", desc = "todo-comments (Trouble)" },
    -- Snacks picker: <a-h> toggles hidden files, <a-i> toggles git-ignored files in the picker.
    -- show_empty keeps the picker open with no results so those toggles stay reachable.
    { "<leader>ct", function() Snacks.picker.todo_comments({ show_empty = true }) end, desc = "todo-comments (Snacks)" },
    { "<leader>cq", "<cmd>TodoQuickFix<CR>", desc = "todo-comments (quickfix)" },
    { "<leader>cl", "<cmd>TodoLocList<CR>", desc = "todo-comments (loclist)" },
  },
  opts = { keywords = { NOTE = { alt = { "INFO", "DEBUG" } } } },
}
