set_poshcontext() {
    POSH_PATH_MAX_WIDTH="$(tput cols)"
    export POSH_PATH_MAX_WIDTH
}

# Add neovim installation path, installed by bob
# https://github.com/MordechaiHadad/bob
if [ -d "$HOME/.local/share/bob/nvim-bin" ] &&
    [[ ":$PATH:" != *":$HOME/.local/share/bob/nvim-bin:"* ]]; then
    export PATH="$HOME/.local/share/bob/nvim-bin:$PATH"
fi

# Add neovim installation path, installed manually from release page
# https://github.com/neovim/neovim/releases
if [ -d "$HOME/.local/share/nvim-release/bin" ] &&
    [[ ":$PATH:" != *":$HOME/.local/share/nvim-release/bin:"* ]]; then
    export PATH="$HOME/.local/share/nvim-release/bin:$PATH"
fi

if [ -d "$HOME/.cargo/bin" ] &&
    [[ ":$PATH:" != *":$HOME/.cargo/bin"* ]]; then
    export PATH="$HOME/.cargo/bin:$PATH"
fi

# Define default editor nvim, vim, vi or nano
if command -v "nvim" &>/dev/null; then
    export EDITOR='nvim'
    alias vimdiff="nvim -d"
    # alias vim="nvim"
elif command -v "vim" &>/dev/null; then
    export EDITOR='vim'
elif command -v "vi" &>/dev/null; then
    export EDITOR='vi'
else
    export EDITOR='nano'
fi

# FZF settings
if command -v "fd" &>/dev/null; then
    FD_BIN_NAME="fd"
elif command -v "fdfind" &>/dev/null; then
    FD_BIN_NAME="fdfind"
fi
if [[ -n $FD_BIN_NAME ]]; then
    # Use fd (https://github.com/sharkdp/fd) for listing path candidates.
    # - The first argument to the function ($1) is the base path to start traversal
    # - See the source code (completion.{bash,zsh}) for the details.
    _fzf_compgen_path() {
        eval "$FD_BIN_NAME --hidden --exclude .git --exclude .venv . \"$1\" | sed 's|^\./||'"
    }
    # Use fd to generate the list for directory completion
    _fzf_compgen_dir() {
        eval "$FD_BIN_NAME --type directory --hidden --exclude .git --exclude .venv . \"$1\" | sed 's|^\./||'"
    }
    FZF_DEFAULT_COMMAND="$FD_BIN_NAME --strip-cwd-prefix --follow --hidden --exclude .git --exclude .venv"
    export FZF_ALT_C_COMMAND="$FZF_DEFAULT_COMMAND --type directory"
    FZF_DEFAULT_COMMAND+=" --type file --type symlink"
    export FZF_DEFAULT_COMMAND
else
    export FZF_DEFAULT_COMMAND="find . \( -path \"*/.git\" -o -path \"*/.venv\" \) \
      -prune -o -type f,l ! -name '.' -printf '%P\n' | sort -V"
    export FZF_ALT_C_COMMAND="find . \( -path \"*/.git\" -o -path \"*/.venv\" \) \
      -prune -o -type d ! -name '.' -printf '%P\n' | sort -V"
fi
export FZF_CTRL_T_COMMAND="$FZF_DEFAULT_COMMAND"

# Set fzf preview options
FZF_PREVIEW_STRING="([[ -f {} ]] && (bat --style=numbers --color=always {} \
2>/dev/null || cat --number {} 2>/dev/null)) || ([[ -d {} ]] && \
(eza --tree --level=2 --color=always --color-scale --icons --group-directories-first \
--all --git {} 2>/dev/null || tree -a -C -L 1 -v --dirsfirst {} \
2>/dev/null)) || echo {} 2>/dev/null | head -200"
export FZF_DEFAULT_OPTS="--height=100% \
  --inline-info \
  --ansi \
  --scheme=history \
  --preview '${FZF_PREVIEW_STRING/$\'\n\'/}' \
  --preview-window=up:60%:hidden \
  --bind=ctrl-/:toggle-preview \
  --bind=alt-j:preview-down \
  --bind=alt-k:preview-up \
  --bind=alt-b:preview-page-up \
  --bind=alt-f:preview-page-down \
  --bind=alt-u:preview-half-page-up \
  --bind=alt-d:preview-half-page-down \
  --bind=alt-up:preview-top \
  --bind=alt-down:preview-bottom \
  --bind=ctrl-space:toggle+up \
  --bind=ctrl-d:half-page-down \
  --bind=ctrl-u:half-page-up \
  --bind=ctrl-f:page-down \
  --bind=ctrl-b:page-up \
  --color=bg+:#313244,bg:#1e1e2e,spinner:#f5e0dc,hl:#f38ba8 \
  --color=fg:#cdd6f4,header:#f38ba8,info:#cba6f7,pointer:#f5e0dc \
  --color=marker:#f5e0dc,fg+:#cdd6f4,prompt:#cba6f7,hl+:#f38ba8"

if command -v "eza" &>/dev/null; then
    export FZF_CTRL_T_OPTS="--preview '${FZF_PREVIEW_STRING/$\'\n\'/}'"
    export FZF_ALT_C_OPTS="--preview 'eza --tree --level=2 --color=always --icons --all --git {}'"

    # Advanced customization of fzf options via _fzf_comprun function
    # - The first argument to the function is the name of the command.
    # - You should make sure to pass the rest of the arguments to fzf.
    _fzf_comprun() {
        local command=$1
        shift

        case "$command" in
        cd | z)
            EZA_OPTS="eza --tree --level=2 --group-directories-first --color=always --color-scale \
          --icons --all --git {}"
            fzf --preview "${EZA_OPTS/$\'\n\'/}" "$@"
            ;;
        export | unset)
            fzf --preview "eval 'echo \${}'" "$@"
            ;;
        ssh)
            fzf --preview "dig {}" "$@"
            ;;
        *)
            fzf --preview "${FZF_PREVIEW_STRING/$\'\n\'/}" "$@"
            ;;
        esac
    }
fi

# ranger filemanager plugins
# fzf_marks
export FZF_MARKS_FILE="$HOME/.fzf-marks"
export FZF_MARKS_CMD="fzf"
export FZF_FZM_OPTS="--cycle +m --ansi --bind=ctrl-o:accept,ctrl-t:toggle --select-1"
export FZF_DMARK_OPTS="--cycle -m --ansi --bind=ctrl-o:accept,ctrl-t:toggle"
# ranger_gpg
export DEFAULT_RECIPIENT="awerebea.21@gmail.com"

# Pass storage path
export PASSWORD_STORE_DIR="$GIT_WORKSPACE/.password-store"

# Set Bat theme
if command -v "bat" &>/dev/null; then
    # catppuccin theme
    bat_config="$(bat --config-dir)"
    if [[ ! -d "$bat_config/catppuccin" ]]; then
        mkdir -p "$bat_config"/themes
        git clone https://github.com/catppuccin/bat.git "$bat_config"/catppuccin
        for file in "$bat_config"/catppuccin/themes/Catppuccin*.tmTheme; do
            if [ -e "$file" ]; then
                theme_name="$(basename "$file")"
                ln -s "$file" "$bat_config"/themes/"${theme_name// /-}"
            fi
        done
        bat cache --build
    fi
    export BAT_THEME="Catppuccin-Mocha"
fi

# Git helper functions
git_current_branch() {
    command git rev-parse --git-dir &>/dev/null || return
    git branch --show-current
}

git_repo_name() {
    local show_help=0 show_full=0
    local usage_msg="Usage: git_repo_name [-h|--help] [-f|--full]
Get the name or full path of the current git repository.

Options:
  -h, --help    Show this help message
  -f, --full    Show full path instead of repository name"

    while [[ $# -gt 0 ]]; do
        case "$1" in
        -h | --help)
            show_help=1
            shift
            ;;
        -f | --full)
            show_full=1
            shift
            ;;
        *)
            echo "git_repo_name: unknown option '$1'" >&2
            echo "$usage_msg" >&2
            return 1
            ;;
        esac
    done

    if [[ $show_help -eq 1 ]]; then
        echo "$usage_msg" >&1
        return 0
    fi

    command git rev-parse --git-dir &>/dev/null || return
    local git_common_dir full_path repo_name
    git_common_dir="$(git rev-parse --git-common-dir)"

    # --git-common-dir is only absolute when it already points outside the
    # current worktree (e.g. a bare repo, or a worktree of a bare repo).
    # Otherwise resolve it relative to cwd, which also covers bare repos
    # accessed directly (git prints "." there, and --show-toplevel fails
    # since a bare repo has no working tree to fall back on).
    if [[ "$git_common_dir" != /* ]]; then
        git_common_dir="$(cd "$git_common_dir" && pwd)"
    fi

    # A common dir literally named ".git" is the metadata dir of a regular
    # worktree; the repository itself is its parent. Anything else (a bare
    # repo, or the shared dir of a worktree attached to a bare repo) already
    # names the repository.
    if [[ "$(basename "$git_common_dir")" = ".git" ]]; then
        full_path="$(dirname "$git_common_dir")"
    else
        full_path="$git_common_dir"
    fi

    if [[ $show_full -eq 1 ]]; then
        echo "$full_path"
    else
        repo_name="$(basename "$full_path")"
        echo "${repo_name%.git}"
    fi
}

git_develop_branch() {
    command git rev-parse --git-dir &>/dev/null || return
    local branch
    for branch in dev devel development; do
        if command git show-ref -q --verify refs/heads/"$branch"; then
            echo "$branch"
            return
        fi
    done
    echo develop
}

git_main_branch() {
    command git rev-parse --git-dir &>/dev/null || return
    local ref
    for ref in refs/{heads,remotes/{origin,upstream}}/{main,trunk,mainline,default}; do
        if command git show-ref -q --verify "$ref"; then
            echo "${ref:t}"
            return
        fi
    done
    echo master
}

# Git aliases/functions
alias cdgrt='cd "$(git rev-parse --show-toplevel)"'
alias g='git'
alias ga='git add'
alias gaa='git add --all'
alias gap='git apply'
alias gau='git add --update'
alias gb='git branch'
alias gbD='git branch -D'
alias gba='git branch --all'
alias gbd='git branch --delete'
alias gbs='git bisect'
alias gbsb='git bisect bad'
alias gbsc='git_current_branch'
alias grn='git_repo_name'
alias grp='git_repo_name -f'
alias gbsg='git bisect good'
alias gbsr='git bisect reset'
alias gbss='git bisect start'
alias gc!='git commit --amend --verbose'
alias gc='git commit --verbose'
alias gcd='git switch "$(git_develop_branch)"'
alias gcl='git clone --recurse-submodules'
alias gclean='git clean --interactive -d'
alias gcm='git switch "$(git_main_branch)"'
alias gcn!='git commit --amend --no-edit --verbose'
alias gco='git checkout'
alias gcp='git cherry-pick'
alias gcpa='git cherry-pick --abort'
alias gcpc='git cherry-pick --continue'
alias gcpd!='GIT_COMMITTER_DATE=$(git log -n 1 --format=%aD) git commit --amend --verbose'
alias gcpdn!='GIT_COMMITTER_DATE=$(git log -n 1 --format=%aD) git commit --amend --no-edit'
alias gcpdns!='GIT_COMMITTER_DATE=$(git log -n 1 --format=%aD) git commit --amend --no-edit --gpg-sign'
alias gcpds!='GIT_COMMITTER_DATE=$(git log -n 1 --format=%aD) git commit --amend --gpg-sign --verbose'
alias gcps='git cherry-pick --skip'
alias gcs='git commit --gpg-sign --verbose'
alias gcud!='git commit --amend --date=now --verbose'
alias gcudn!='git commit --amend --date=now --no-edit --verbose'
alias gd='git diff --no-ext-diff'
alias gdca='git diff --no-ext-diff --cached'
alias gdcaed='git diff --ext-diff --cached'
alias gdcw='git diff --no-ext-diff --cached --word-diff'
alias gded='git diff --ext-diff'
alias gdh='git -c delta.side-by-side=true diff --no-ext-diff'
alias gds='git diff --no-ext-diff --staged'
alias gdsed='git diff --ext-diff --staged'
alias ggsup='git branch --set-upstream-to=origin'
alias gl='git pull'
# shellcheck disable=2154
alias glall='git branch -r | grep -v "\->" | while read remote; do git branch --track "${remote#origin/}" "$remote"; done'
alias glg='git log --stat'
alias glgp='git log --stat --patch --no-ext-diff'
alias glgped='git log --stat --patch --ext-diff'
alias glo='git log --oneline --decorate'
alias gloga='git log --oneline --decorate --graph --all'
alias glpf='git log --pretty=fuller'
alias glr='git pull --rebase=merges --verbose'
alias gls='git ls-files'
alias glsa='git ls-files "$(git rev-parse --show-toplevel)"'
alias gm='git merge'
alias gma='git merge --abort'
alias gmc='git merge --continue'
alias gp='git push'
alias gpd='git push --dry-run'
alias gpf!='git push --force'
alias gpf='git push --force-with-lease'
alias gpsup='git push --set-upstream origin "$(git_current_branch)"'
alias gr='git remote'
alias gra='git remote add'
alias grb='git rebase'
alias grba='git rebase --abort'
alias grbc='git rebase --continue'
alias grbi='git rebase --interactive'
alias grbipd='git rebase --interactive --committer-date-is-author-date'
alias grbipdrm='git rebase --interactive --committer-date-is-author-date --rebase-merges'
alias grbirm='git rebase --interactive --rebase-merges'
alias grbpd='git rebase --committer-date-is-author-date'
alias grbpdrm='git rebase --committer-date-is-author-date --rebase-merges'
alias grbrm='git rebase --rebase-merges'
alias grbs='git rebase --skip'
alias grev='git revert'
alias greva='git revert --abort'
alias grevc='git revert --continue'
alias grevq='git revert --quit'
alias grh='git reset'
alias grhh='git reset --hard'
alias grmv='git remote rename'
alias grrm='git remote remove'
alias grs='git restore'
alias grset='git remote set-url'
alias grt='git rev-parse --show-toplevel'
alias grv='git remote --verbose'
alias gss='git status --short'
alias gst='git status'
alias gsta='git stash push'
alias gstaa='git stash apply'
alias gstc='git stash clear'
alias gstd='git stash drop'
alias gstl='git stash list'
alias gstp='git stash pop'
alias gsts='git stash show --text --no-ext-diff'
alias gstsed='git stash show --text --ext-diff'
alias gsu='git submodule update'
alias gsw='git switch'
alias gswc='git switch --create'
alias gupv='git pull --rebase --verbose'

# Terraform aliases/functions
alias tfst='terraform state'
alias tfsl='terraform state list'
alias tfss='terraform state show'

# kubectl aliases
alias kconf='kubectl config'

git_track_all_remote_branches() {
    local remote_name="${1:-origin}" remote
    while IFS= read -r remote; do
        remote="${remote##*( )}"
        local branch_name="${remote#"$remote_name"/}"
        if ! git show-ref --verify --quiet "refs/heads/$branch_name"; then
            git branch --track "$branch_name" "$remote"
        fi
    done <<<"$(git branch -r | grep -v '\->' | grep "^\s\+$remote_name/")"
}
alias git-track-remotes='git_track_all_remote_branches'

git_remote_fetch_references() {
    local remote_name="${1:-origin}"
    git config remote."$remote_name".fetch "+refs/heads/*:refs/remotes/$remote_name/*"
}
alias grefs='git_remote_fetch_references'

# yazi file manager
if command -v "yazi" &>/dev/null; then
    function yy() {
        local tmp
        tmp="$(mktemp -t "yazi-cwd.XXXXXX")"
        yazi "$@" --cwd-file="$tmp"
        if cwd="$(cat -- "$tmp")" && [ "$cwd" != "" ] && [ "$cwd" != "$PWD" ]; then
            \cd -- "$cwd" || return
        fi
        rm -f -- "$tmp"
    }
fi

# fzf-git-branches https://github.com/awerebea/fzf-git-branches
# Auto install: clone it and put the program on PATH as fzf-git-branches
if [[ ! -e "$HOME/.fzf-git-branches" ]]; then
    git clone https://github.com/awerebea/fzf-git-branches "$HOME/.fzf-git-branches"
fi
if [[ -f "$HOME/.fzf-git-branches/fzf_git_branches.py" &&
    ! -e "$HOME/.local/bin/fzf-git-branches" ]]; then
    mkdir -p "$HOME/.local/bin"
    ln -s "$HOME/.fzf-git-branches/fzf_git_branches.py" \
        "$HOME/.local/bin/fzf-git-branches"
fi
# Shell integration: the fgb function, which changes to the worktree it jumps
# to, and completion. The init output is cached (python adds ~40ms per shell
# start) and regenerated when the program is newer than the cache.
if [[ -f "$HOME/.fzf-git-branches/fzf_git_branches.py" ]]; then
    __fgb_shell=bash
    [[ -n "${ZSH_VERSION-}" ]] && __fgb_shell=zsh
    __fgb_init="${XDG_CACHE_HOME:-$HOME/.cache}/fzf-git-branches/init.$__fgb_shell"
    if [[ ! -s "$__fgb_init" ||
        "$HOME/.fzf-git-branches/fzf_git_branches.py" -nt "$__fgb_init" ]]; then
        mkdir -p "${__fgb_init%/*}"
        "$HOME/.fzf-git-branches/fzf_git_branches.py" init "$__fgb_shell" \
            >"$__fgb_init" || rm -f "$__fgb_init"
    fi
    # shellcheck disable=1090
    [[ -s "$__fgb_init" ]] && source "$__fgb_init"
    unset __fgb_shell __fgb_init
    # Functions rather than aliases: .zshrc unaliases gwt after this file to
    # drop the oh-my-zsh git plugin's alias, and `function` defines them even
    # where such an alias exists
    function gbl() {
        fgb branch list "$@"
    }
    function gbm() {
        fgb branch manage "$@"
    }
    function gwl() {
        fgb worktree list "$@"
    }
    function gwm() {
        fgb worktree manage "$@"
    }
    function gwa() {
        fgb worktree add --confirm "$@"
    }
    function gwt() {
        fgb worktree total --confirm "$@"
    }
fi

# fzf-cd (cdf): change directory with fzf, see scripts/.local/bin/fzf_cd.py
# (installed as ~/.local/bin/fzf-cd, see the README). Shell integration: the
# cdf function, which changes to the directory picked. The init output is
# cached (python adds ~40ms per shell start) and regenerated when the program
# is newer than the cache.
if command -v fzf-cd &>/dev/null; then
    export FZF_CD_DEPTH="${FZF_CD_DEPTH:-5}"
    __fzfcd_shell=bash
    [[ -n "${ZSH_VERSION-}" ]] && __fzfcd_shell=zsh
    __fzfcd_init="${XDG_CACHE_HOME:-$HOME/.cache}/fzf-cd/init.$__fzfcd_shell"
    if [[ ! -s "$__fzfcd_init" || "$(command -v fzf-cd)" -nt "$__fzfcd_init" ]]; then
        mkdir -p "${__fzfcd_init%/*}"
        fzf-cd init "$__fzfcd_shell" >"$__fzfcd_init" || rm -f "$__fzfcd_init"
    fi
    # shellcheck disable=1090
    [[ -s "$__fzfcd_init" ]] && source "$__fzfcd_init"
    unset __fzfcd_shell __fzfcd_init
fi

# enable direnv
if command -v "direnv" &>/dev/null; then
    export DIRENV_LOG_FORMAT=
    if [[ -n "${ZSH_VERSION-}" ]]; then
        eval "$(direnv hook zsh)"
    else
        eval "$(direnv hook bash)"
    fi
fi

# enable zoxide
if command -v "zoxide" &>/dev/null; then
    export _ZO_ECHO=1
    if [[ -n "${ZSH_VERSION-}" ]]; then
        eval "$(zoxide init zsh)"
    else
        eval "$(zoxide init bash)"
    fi
    EZA_ZOXIDE_OPTS="eza --tree --level=2 --group-directories-first --color=always --color-scale \
    --icons --all --git {2}"
    export _ZO_FZF_OPTS="$FZF_DEFAULT_OPTS \
    --preview '${EZA_ZOXIDE_OPTS/$\'\n\'/}' \
    --bind=tab:down,shift-tab:up \
    --height=40% \
    --info=inline \
    --no-sort \
    --reverse \
    --select-1 \
    --cycle \
    "
    # alias cd="z"
fi

# oh-my-tmux https://github.com/gpakosz/.tmux.git
if command -v "tmux" &>/dev/null && [ ! -d "$HOME/.tmux" ]; then
    git clone https://github.com/gpakosz/.tmux.git "$HOME/.tmux"
    ln -s "$HOME/.tmux/.tmux.conf" "$HOME/.tmux.conf"
fi

# docker aliases
if command -v docker &>/dev/null; then
    DOCKER_CMD="docker"

    # Docker group is a Linux-specific mechanism.
    # Docker Desktop on macOS does not require sudo.
    if [[ "$(uname)" != "Darwin" ]] && ! groups | awk '/docker/ {found=1} END {exit !found}'; then
        DOCKER_CMD="sudo $DOCKER_CMD"
    fi
elif command -v podman &>/dev/null; then
    DOCKER_CMD="podman"
fi

if [[ -n "$DOCKER_CMD" ]]; then
    alias dksa="$DOCKER_CMD stop \$($DOCKER_CMD ps -q)"
    alias dkrc="$DOCKER_CMD rm \$($DOCKER_CMD container ls -qa)"
    alias dkri="$DOCKER_CMD rmi \$($DOCKER_CMD image ls -qa)"
    alias dkreset="dksa && dkrc && dkri"
    alias dk="$DOCKER_CMD"
    alias dkc="$DOCKER_CMD compose"
fi

# Enable Helm zsh completion
# shellcheck disable=1090
if command -v helm >/dev/null 2>&1; then
    if [ "${ZSH_VERSION-}" != "" ]; then
        shell="zsh"
    elif [ "${BASH_VERSION-}" != "" ]; then
        shell="bash"
    else
        shell="bash" # fallback
    fi
    source <(helm completion "$shell")
fi

if [[ "$(uname)" == "Darwin" ]]; then
    # Fix GPG password input in terminal (TTY)
    # shellcheck disable=2155
    export GPG_TTY=$(tty)
fi

if [[ -f /home/linuxbrew/.linuxbrew/bin/brew ]]; then
    eval "$(/home/linuxbrew/.linuxbrew/bin/brew shellenv)"
fi

if command -v tfws-profile.sh >/dev/null 2>&1; then
    tfws-profile() {
        eval "$(tfws-profile.sh)"
    }
    alias tfwsp='tfws-profile'
fi

if command -v fzf >/dev/null 2>&1; then
    aws-profile-select() {
        local query="$*"
        local -a files=()
        [[ -f "$HOME/.aws/config" ]] && files+=("$HOME/.aws/config")
        [[ -f "$HOME/.aws/credentials" ]] && files+=("$HOME/.aws/credentials")

        if [[ ${#files[@]} -eq 0 ]]; then
            echo "aws-profile-select: no ~/.aws/config or ~/.aws/credentials found" >&2
            return 1
        fi

        local profiles
        profiles=$(awk '
            /^\[.*\]$/ {
                name = $0
                gsub(/^\[(profile )?/, "", name)
                gsub(/\]$/, "", name)
                print name
            }
        ' "${files[@]}" | sort -u)

        if [[ -z "$profiles" ]]; then
            echo "aws-profile-select: no AWS profiles found" >&2
            return 1
        fi

        # Renders a "[profile]" header followed by its "Key: value" fields,
        # used as the fzf preview for the currently highlighted profile.
        local preview_awk='
            function title_case(key,    n, i, parts, out) {
                n = split(key, parts, "_")
                out = ""
                for (i = 1; i <= n; i++) {
                    out = out (i > 1 ? " " : "") toupper(substr(parts[i], 1, 1)) substr(parts[i], 2)
                }
                return out
            }
            /^\[.*\]$/ {
                name = $0
                gsub(/^\[(profile )?/, "", name)
                gsub(/\]$/, "", name)
                printing = (name == want)
                if (printing) print "[" name "]"
                next
            }
            printing && /=/ {
                line = $0
                sub(/^[ \t]+/, "", line)
                sub(/[ \t]*#.*/, "", line)
                if (line == "") next
                split(line, kv, "=")
                key = kv[1]
                gsub(/[ \t]+$/, "", key)
                val = substr(line, index(line, "=") + 1)
                gsub(/^[ \t]+|[ \t]+$/, "", val)
                print title_case(key) ": " val
            }
        '

        local files_str=""
        local f
        for f in "${files[@]}"; do
            files_str+=" \"$f\""
        done
        local preview_cmd="awk -v want={} '${preview_awk}'${files_str}"

        local selected
        selected=$(printf '%s\n' "$profiles" | fzf \
            --query="$query" \
            --height='50%' \
            --layout='reverse' \
            --header='Select AWS profile' \
            --preview-window='right:50%:wrap:hidden' \
            --preview="$preview_cmd")

        [[ -z "$selected" ]] && return 1

        export AWS_PROFILE="$selected"
        echo "AWS_PROFILE set to '$selected'"
    }
    alias aps='aws-profile-select'
fi

if command -v keepass-navigator >/dev/null 2>&1; then
    kpn() {
        keepass-navigator \
            --secret-name keepass-bright \
            --database "$HOME/Documents/KeePass/BrightMLS.kdbx" \
            --exclude "Title"
    }
fi

if [[ -f "$HOME/.local/bin/run-until" ]]; then
    source "$HOME/.local/bin/run-until"
fi

if command -v pipx >/dev/null 2>&1; then
    export PIPX_HOME="$HOME/.local/pipx"
    export PIPX_BIN_DIR="$HOME/.local/bin"
fi

if [ -d "/opt/homebrew/opt/trash-cli/bin" ] &&
    [[ ":$PATH:" != *":/opt/homebrew/opt/trash-cli/bin:"* ]]; then
    export PATH="/opt/homebrew/opt/trash-cli/bin:$PATH"
fi
