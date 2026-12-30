load_dotenv_safe() {
  local env_file="$1"
  [ -f "$env_file" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    case "$line" in
      ""|\#*) continue ;;
    esac
    line="${line#export }"
    case "$line" in
      *=*)
        local k="${line%%=*}"
        local v="${line#*=}"
        k="${k//[[:space:]]/}"
        [ -n "$k" ] || continue
        if [ "${#v}" -ge 2 ]; then
          case "$v" in
            \"*\") v="${v#\"}"; v="${v%\"}" ;;
            \'*\') v="${v#\'}"; v="${v%\'}" ;;
          esac
        fi
        printf -v "$k" '%s' "$v"
        export "$k"
        ;;
    esac
  done < "$env_file"
}
